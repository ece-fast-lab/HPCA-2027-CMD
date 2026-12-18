#include "llvm/ADT/DenseMap.h"
#include "llvm/ADT/SmallPtrSet.h"
#include "llvm/ADT/SmallString.h"
#include "llvm/ADT/SmallVector.h"
#include "llvm/ADT/StringMap.h"
#include "llvm/Analysis/AliasAnalysis.h"
#include "llvm/Analysis/LoopInfo.h"
#include "llvm/Analysis/MemoryBuiltins.h"
#include "llvm/Analysis/MemoryLocation.h"
#include "llvm/Analysis/TargetLibraryInfo.h"
#include "llvm/Analysis/ValueTracking.h"
#include "llvm/IR/CFG.h"
#include "llvm/IR/Constants.h"
#include "llvm/IR/DebugInfoMetadata.h"
#include "llvm/IR/Dominators.h"
#include "llvm/IR/IRBuilder.h"
#include "llvm/IR/InstIterator.h"
#include "llvm/IR/IntrinsicInst.h"
#include "llvm/IR/Module.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Passes/PassPlugin.h"
#include "llvm/Support/ErrorHandling.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/Transforms/Utils/BasicBlockUtils.h"

#include <cstdlib>
#include <string>

using namespace llvm;

namespace {

constexpr StringLiteral RegionMarker = "cmdp_region_candidate";
constexpr StringLiteral RegionEndMarker = "cmdp_region_candidate_end";
constexpr StringLiteral HintMarker = "cmdp_hint_candidate";
constexpr StringLiteral VaMarker = "cmdp_va8_candidate";
constexpr StringLiteral FidMarker = "cmdp_fid16_candidate";
constexpr StringLiteral PhaseBegin = "cmdp_phase_begin";
constexpr StringLiteral LegacyBegin = "cmdp_init_complete";
constexpr StringLiteral PhaseEnd = "cmdp_phase_end";
constexpr uint64_t CacheLineSize = 64;

enum class Classification {
    Accepted,
    Rejected,
    Unknown,
};

enum class BoundaryProof {
    Inside,
    Outside,
    RuntimeGuard,
};

struct Evidence {
    std::string kind;
    std::string location;
    std::string detail;
};

struct HintInfo {
    CallInst *marker = nullptr;
    CallInst *device_registration = nullptr;
    bool in_phase = false;
    Classification classification = Classification::Unknown;
    BoundaryProof boundary = BoundaryProof::RuntimeGuard;
    std::string reason;
    SmallVector<std::pair<std::string, std::string>, 2> origins;
    SmallVector<Evidence> reads;
    SmallVector<Evidence> writes;
    SmallVector<Evidence> unknowns;
    SmallVector<Evidence> callbacks;
    unsigned disjoint_stores = 0;
    Value *guard_limit = nullptr;
    bool hoisted = false;
};

struct RegionGroup {
    SmallVector<CallInst *> candidates;
    SmallVector<CallInst *> lifetime_ends;
    SmallVector<unsigned> hint_indices;
    SmallPtrSet<CallInst *, 4> registers;
    SmallPtrSet<CallInst *, 4> unregisters;
};

Function *calledFunction(CallBase &call) {
    return dyn_cast<Function>(call.getCalledOperand()->stripPointerCasts());
}

bool isCallTo(CallBase &call, StringRef name) {
    Function *callee = calledFunction(call);
    return callee && (callee->getName() == name ||
                      (name == PhaseBegin && callee->getName() == LegacyBegin));
}

bool isHint(CallBase &call) {
    return isCallTo(call, HintMarker) || isCallTo(call, VaMarker) ||
           isCallTo(call, FidMarker);
}

bool isCmdPControlCall(CallBase &call) {
    Function *callee = calledFunction(call);
    if (callee == nullptr) {
        return false;
    }
    StringRef name = callee->getName();
    return name == RegionMarker || name == RegionEndMarker ||
           isHint(call) || name == PhaseBegin || name == LegacyBegin ||
           name == PhaseEnd ||
           name == "cmdp_register" || name == "cmdp_unregister" ||
           name == "cmdp_hint" || name == "cmdp_register_region" ||
           name == "cmdp_hint_region" || name == "cmdp_unregister_region";
}

std::string markerName(CallBase &call, unsigned index) {
    if (call.arg_size() <= index) {
        return {};
    }
    StringRef value;
    if (!getConstantStringInfo(call.getArgOperand(index), value, 0, false) ||
        !value.consume_back(StringRef("\0", 1)) || value.contains('\0')) {
        return {};
    }
    return value.str();
}

std::string sourceLocation(const Instruction &instruction) {
    const DebugLoc &location = instruction.getDebugLoc();
    if (!location) {
        return "<no debug location>";
    }
    const DILocation *debug = location.get();
    // For inlined C++ scopes report the annotation in the application.
    while (debug->getInlinedAt() && debug->getFilename().endswith("cmdp.h"))
        debug = debug->getInlinedAt();
    SmallString<256> path(debug->getDirectory());
    sys::path::append(path, debug->getFilename());
    return (Twine(path) + ":" + Twine(debug->getLine()) + ":" +
            Twine(debug->getColumn()))
        .str();
}

std::string operandText(Value *value) {
    std::string text;
    raw_string_ostream stream(text);
    value->printAsOperand(stream, false);
    return stream.str();
}

StringRef classificationName(Classification classification) {
    switch (classification) {
        case Classification::Accepted:
            return "ACCEPTED";
        case Classification::Rejected:
            return "REJECTED";
        case Classification::Unknown:
            return "UNKNOWN";
    }
    llvm_unreachable("invalid CMD-P classification");
}

StringRef boundaryName(BoundaryProof proof) {
    switch (proof) {
        case BoundaryProof::Inside:
            return "statically-contained";
        case BoundaryProof::Outside:
            return "statically-outside";
        case BoundaryProof::RuntimeGuard:
            return "compiler-runtime-guard";
    }
    llvm_unreachable("invalid CMD-P boundary proof");
}

StringRef aliasName(AliasResult result) {
    if (result == AliasResult::NoAlias) {
        return "NoAlias";
    }
    if (result == AliasResult::MustAlias) {
        return "MustAlias";
    }
    if (result == AliasResult::PartialAlias) {
        return "PartialAlias";
    }
    return "MayAlias";
}

// A phase and its surrounding registration have separate CFG lifetimes.
// We only merge identical reaching starts. Ambiguous joins fail closed.
struct Scope {
    DenseMap<const Instruction *, CallInst *> before;
    DenseMap<CallInst *, SmallVector<CallInst *, 2>> ends;
    bool has_markers = false;
    std::string error;
};

bool sameRange(Value *a, Value *a_size, Value *b, Value *b_size) {
    return a && b && a_size && b_size && a_size == b_size &&
           a->stripPointerCasts() == b->stripPointerCasts() &&
           !isa<ConstantPointerNull>(a->stripPointerCasts()) &&
           !isa<UndefValue>(a->stripPointerCasts()) && !isa<UndefValue>(a_size);
}

Scope traceScope(Function &function, const Scope *phases = nullptr,
                 StringRef name = {}) {
    Scope result;
    DenseMap<BasicBlock *, CallInst *> incoming;
    SmallVector<BasicBlock *> worklist;
    incoming[&function.getEntryBlock()] = nullptr;
    worklist.push_back(&function.getEntryBlock());
    while (!worklist.empty()) {
        BasicBlock *block = worklist.pop_back_val();
        CallInst *active = incoming.lookup(block);
        for (Instruction &inst : *block) {
            result.before[&inst] = active;
            auto *call = dyn_cast<CallBase>(&inst);
            if (!call)
                continue;
            if (active && ((isa<CallInst>(call) && !call->doesNotThrow()) ||
                           call->hasFnAttr(Attribute::ReturnsTwice))) {
                result.error = "scope can be left without running its cleanup";
            }
            bool begin = isCallTo(*call, phases ? RegionMarker : PhaseBegin);
            bool end = isCallTo(*call, phases ? RegionEndMarker : PhaseEnd);
            if ((!begin && !end) || (phases && markerName(*call, 2) != name))
                continue;
            result.has_markers = true;
            auto *marker = dyn_cast<CallInst>(call);
            if (!marker || (phases && phases->before.lookup(marker))) {
                result.error = "unsupported marker or lifetime change inside a phase";
                continue;
            }
            if (begin) {
                if (active)
                    result.error = "nested markers";
                active = marker;
            } else if (!active) {
                result.error = "unmatched end marker";
            } else {
                if (phases && !sameRange(active->getArgOperand(0),
                                         active->getArgOperand(1),
                                         marker->getArgOperand(0),
                                         marker->getArgOperand(1)))
                    result.error = "registration and end have different ranges";
                result.ends[active].push_back(marker);
                active = nullptr;
            }
        }
        if (succ_empty(block) && active)
            result.error = "scope reaches an exit without cleanup";
        for (BasicBlock *next : successors(block)) {
            auto entry = incoming.try_emplace(next, active);
            if (entry.second)
                worklist.push_back(next);
            else if (entry.first->second != active)
                result.error = "ambiguous scope at control-flow join";
        }
    }
    return result;
}

// An unmarked helper is usable only if every call site is known. Translate
// formal arguments along each call edge. Never use a region label as a proof.
Value *inCaller(Value *value, CallBase &site) {
    if (!value)
        return nullptr;
    if (value->getType()->isPointerTy())
        value = value->stripPointerCasts();
    if (isa<Constant>(value))
        return value;
    auto *arg = dyn_cast<Argument>(value);
    if (!arg || arg->getArgNo() >= site.arg_size() ||
        site.isByValArgument(arg->getArgNo()))
        return nullptr;
    return site.getArgOperand(arg->getArgNo());
}

struct Context {
    CallInst *phase;
    CallInst *registration;
};

using Callers = DenseMap<Function *, SmallVector<CallBase *>>;
using Scopes = DenseMap<Function *, Scope>;

class ContextAnalysis {
    const Callers &callers;
    const Scopes &phases;
    const Scopes &lifetimes;
    SmallPtrSet<Function *, 8> path;
    unsigned budget = 1024;

  public:
    ContextAnalysis(const Callers &callers, const Scopes &phases,
                    const Scopes &lifetimes)
        : callers(callers), phases(phases), lifetimes(lifetimes) {}

    std::string resolve(CallBase &site, Value *base, Value *size,
                        SmallVectorImpl<Context> &contexts) {
        Function *fn = site.getFunction();
        const Scope &phase = phases.find(fn)->second;
        if (!budget || !path.insert(fn).second)
            return "recursive or excessive call paths";
        --budget;
        if (!base || !size)
            return "cannot translate the declared range to the phase owner";
        if (!phase.error.empty())
            return phase.error;
        if (phase.has_markers) {
            CallInst *begin = phase.before.lookup(&site);
            if (!begin || !phase.ends.count(begin))
                return "hint can execute outside a matched phase";
            auto entry = lifetimes.find(fn);
            if (entry == lifetimes.end())
                return "no matching registration in the phase owner";
            const Scope &life = entry->second;
            if (!life.error.empty())
                return life.error;
            CallInst *reg = life.before.lookup(begin);
            if (!reg || !life.ends.count(reg))
                return "no live registration covering the phase";
            if (!sameRange(base, size, reg->getArgOperand(0), reg->getArgOperand(1)))
                return "hint base or size differs from the live registration";
            for (auto &ctx : contexts)
                if (ctx.phase == begin) {
                    path.erase(fn);
                    return {};
                }
            contexts.push_back({begin, reg});
        } else {
            auto it = callers.find(fn);
            if (!fn->hasLocalLinkage() || fn->hasAddressTaken() ||
                it == callers.end() || it->second.empty())
                return "helper has external, indirect or unknown callers";
            for (CallBase *caller : it->second) {
                if (caller->getFunctionType() != fn->getFunctionType())
                    return "incompatible caller signature";
                auto error = resolve(*caller, inCaller(base, *caller),
                                     inCaller(size, *caller), contexts);
                if (!error.empty())
                    return error;
            }
        }
        path.erase(fn);
        return {};
    }
};

BoundaryProof proveBoundary(CallInst &hint, const DataLayout &layout) {
    auto *region_size = dyn_cast<ConstantInt>(hint.getArgOperand(1));
    auto *hint_size = dyn_cast<ConstantInt>(hint.getArgOperand(3));
    if ((region_size && region_size->isZero()) ||
        (hint_size && hint_size->isZero()))
        return BoundaryProof::Outside;
    if (region_size == nullptr || hint_size == nullptr) {
        return BoundaryProof::RuntimeGuard;
    }

    int64_t region_offset = 0;
    int64_t hint_offset = 0;
    Value *region_object = GetPointerBaseWithConstantOffset(
        hint.getArgOperand(0),
        region_offset,
        layout);
    Value *hint_object = GetPointerBaseWithConstantOffset(
        hint.getArgOperand(2),
        hint_offset,
        layout);
    if (region_object->stripPointerCasts() !=
        hint_object->stripPointerCasts()) {
        return BoundaryProof::RuntimeGuard;
    }

    const uint64_t region_bytes = region_size->getZExtValue();
    const uint64_t hint_bytes = hint_size->getZExtValue();
    if (hint_offset < region_offset) {
        return BoundaryProof::Outside;
    }
    const uint64_t relative = uint64_t(hint_offset) - uint64_t(region_offset);
    if (relative > UINT64_MAX - hint_bytes) {
        return BoundaryProof::Outside;
    }

    /*
     * Without a 64-byte-aligned region base, an absolute line boundary cannot
     * be derived from a relative offset. Keep a compiler-generated runtime
     * guard in that case.
     */
    MaybeAlign alignment;
    if (auto *global = dyn_cast<GlobalObject>(region_object)) {
        alignment = global->getAlign();
    } else if (auto *alloca = dyn_cast<AllocaInst>(region_object)) {
        alignment = alloca->getAlign();
    }
    if (!alignment || alignment->value() < CacheLineSize ||
        region_offset % int64_t(CacheLineSize) != 0) {
        return BoundaryProof::RuntimeGuard;
    }

    const uint64_t last = relative + hint_bytes - 1;
    if (last > UINT64_MAX - CacheLineSize) {
        return BoundaryProof::Outside;
    }
    const uint64_t line_end =
        (last + CacheLineSize) & ~(CacheLineSize - 1);
    return line_end <= region_bytes ? BoundaryProof::Inside
                                    : BoundaryProof::Outside;
}

void addAccessEvidence(
    SmallVectorImpl<Evidence> &output,
    StringRef kind,
    Instruction &instruction,
    AliasResult alias) {
    output.push_back(
        {kind.str(),
         sourceLocation(instruction),
         (Twine("alias=") + aliasName(alias)).str()});
}

// Ask LLVM about the complete declared byte interval in the current function.
// A dynamic length covers the remainder of the allocation conservatively.
MemoryLocation fullRegion(Value *base, Value *size) {
    if (auto *bytes = dyn_cast<ConstantInt>(size))
        return MemoryLocation(base, LocationSize::precise(bytes->getZExtValue()));
    return MemoryLocation::getAfter(base);
}

// Track object lifetime separately from read-only phase effects. Ordinary
// stores between phases are legal. The registration must still describe
// live storage, including on paths that return early or unwind.
bool mayEndLifetime(CallBase &call, const MemoryLocation &region,
                    AAResults &aa, const TargetLibraryInfo &tli) {
    if (auto *intr = dyn_cast<IntrinsicInst>(&call)) {
        if (intr->getIntrinsicID() == Intrinsic::lifetime_end ||
            intr->getIntrinsicID() == Intrinsic::lifetime_start)
            return !aa.isNoAlias(MemoryLocation::getBeforeOrAfter(intr->getArgOperand(1)),
                                 region);
        if (intr->getIntrinsicID() == Intrinsic::stackrestore)
            return isa<AllocaInst>(getUnderlyingObject(region.Ptr));
    }
    Function *fn = calledFunction(call);
    if (isFreeCall(&call, &tli) || isReallocLikeFn(&call, &tli) ||
        (fn && (fn->getName() == "munmap" || fn->getName() == "mremap"))) {
        return call.arg_empty() || !call.getArgOperand(0)->getType()->isPointerTy() ||
               !aa.isNoAlias(MemoryLocation::getBeforeOrAfter(call.getArgOperand(0)),
                             region);
    }
    return false;
}

void checkLifetime(HintInfo &hint, const Context &ctx, const Scope &life,
                   const Scope &phases, FunctionAnalysisManager &fam) {
    auto *reg = ctx.registration;
    auto &fn = *reg->getFunction();
    auto &aa = fam.getResult<AAManager>(fn);
    const auto &tli = fam.getResult<TargetLibraryAnalysis>(fn);
    auto region = fullRegion(reg->getArgOperand(0), reg->getArgOperand(1));
    for (Instruction &inst : instructions(fn)) {
        if (life.before.lookup(&inst) != reg)
            continue;
        auto *call = dyn_cast<CallBase>(&inst);
        if (!call || isCmdPControlCall(*call) || isa<DbgInfoIntrinsic>(call))
            continue;
        // PhaseEffects checks this phase, including its callees. All other
        // phases sharing this registration must also keep its storage live.
        if (phases.before.lookup(&inst) == ctx.phase)
            continue;
        if (mayEndLifetime(*call, region, aa, tli) ||
            (!call->hasFnAttr(Attribute::NoFree) &&
             isModSet(aa.getModRefInfo(call, region)))) {
            hint.unknowns.push_back({"unresolved-region-lifetime", sourceLocation(inst),
                                     "call may release or replace a live region"});
        }
    }
}

// Facts belong to one call edge. A helper can be reached with different
// scratch arrays or callbacks at different sites. Never merge the favorable
// facts from one invocation into the next.
struct CallFacts {
    SmallPtrSet<const Value *, 8> separate;
    DenseMap<const Value *, Function *> targets;

    Function *target(Value *v) const {
        v = v->stripPointerCasts();
        if (auto *fn = dyn_cast<Function>(v))
            return fn;
        return targets.lookup(v);
    }

    // All possible underlying objects must be disjoint. A load from a
    // scratch pointer field does not inherit the field's separation.
    bool disjoint(const Value *ptr, AAResults &aa,
                  const MemoryLocation &region) const {
        SmallVector<const Value *, 4> roots;
        getUnderlyingObjects(ptr, roots);
        if (roots.empty())
            return false;
        for (const Value *root : roots) {
            if (isa<UndefValue>(root))
                return false;
            if (!separate.count(root) &&
                !aa.isNoAlias(MemoryLocation::getBeforeOrAfter(root), region))
                return false;
        }
        return true;
    }

    CallFacts translate(CallBase &call, Function &fn, AAResults &aa,
                        const MemoryLocation &region) const {
        CallFacts child;
        for (Argument &arg : fn.args()) {
            if (!arg.getType()->isPointerTy() || call.isByValArgument(arg.getArgNo()))
                continue;
            Value *actual = call.getArgOperand(arg.getArgNo());
            if (auto *fn_arg = target(actual))
                child.targets[&arg] = fn_arg;
            if (disjoint(actual, aa, region))
                child.separate.insert(&arg);
        }
        return child;
    }
};

class PhaseEffects {
    FunctionAnalysisManager &analyses;
    const Scopes &phases;
    const SmallPtrSetImpl<Function *> &controls;
    HintInfo &hint;
    SmallPtrSet<Function *, 8> active;
    unsigned budget = 1024;

    void unknown(Instruction &inst, StringRef reason) {
        hint.unknowns.push_back({reason.str(), sourceLocation(inst),
                                 inst.getFunction()->getName().str()});
    }

    void inspectCall(CallBase &call, const MemoryLocation &region, AAResults &aa,
                     const CallFacts &facts) {
        Function *fn = facts.target(call.getCalledOperand());
        if (isCallTo(call, PhaseEnd) || isHint(call) ||
            isa<DbgInfoIntrinsic>(call))
            return;
        if (isCmdPControlCall(call) || (fn && controls.count(fn))) {
            unknown(call, "nested-phase-or-lifetime-control");
            return;
        }
        if (mayEndLifetime(call, region, aa,
                           analyses.getResult<TargetLibraryAnalysis>(*call.getFunction()))) {
            unknown(call, "region-lifetime-change");
            return;
        }
        if (call.isInlineAsm() && call.mayWriteToMemory()) {
            unknown(call, "inline-asm-memory-effect");
            return;
        }
        bool exact = fn && fn->hasExactDefinition() && !fn->isInterposable() &&
                     !call.hasOperandBundles() && !fn->isVarArg() &&
                     fn->getFunctionType() == call.getFunctionType() &&
                     fn->getCallingConv() == call.getCallingConv();
        if (!calledFunction(call) && exact && fn->onlyReadsMemory()) {
            // The actual implementation carries this LLVM attribute. A
            // const pointer or a suggestive function name proves nothing.
            hint.callbacks.push_back({"readonly-callback", sourceLocation(call),
                                      fn->getName().str()});
            return;
        }
        ModRefInfo effects = aa.getModRefInfo(&call, region);
        if (!isModSet(effects)) {
            if (isRefSet(effects) && call.onlyReadsMemory()) {
                for (Value *arg : call.args()) {
                    if (arg->getType()->isPointerTy() &&
                        getUnderlyingObject(arg) == getUnderlyingObject(region.Ptr)) {
                        hint.reads.push_back({"readonly-call", sourceLocation(call),
                                              fn ? fn->getName().str() : "<indirect>"});
                        break;
                    }
                }
            }
            return;
        }

        // A call can modify an escaped pointer even without pointer arguments.
        // For an exact definition refine ModRef in the callee with a local
        // carrier of the same region. Never query function AA with foreign SSA.
        if (exact) {
            const Value *carrier = isa<Constant>(region.Ptr) ? region.Ptr : nullptr;
            for (Argument &arg : fn->args()) {
                Value *actual = call.getArgOperand(arg.getArgNo());
                if (actual->getType()->isPointerTy() &&
                    !call.isByValArgument(arg.getArgNo()) &&
                    actual->stripPointerCasts() == region.Ptr->stripPointerCasts()) {
                    carrier = &arg;
                    break;
                }
            }
            if (carrier && !active.count(fn) && budget) {
                scan(*fn, MemoryLocation(carrier, region.Size), nullptr,
                     facts.translate(call, *fn, aa, region));
                return;
            }
        }
        hint.unknowns.push_back({"unresolved-modref-call", sourceLocation(call),
                                 fn ? fn->getName().str() : "<indirect>"});
    }

  public:
    PhaseEffects(FunctionAnalysisManager &analyses, const Scopes &phases,
                 const SmallPtrSetImpl<Function *> &controls, HintInfo &hint)
        : analyses(analyses), phases(phases), controls(controls), hint(hint) {}

    void scan(Function &fn, const MemoryLocation &region, CallInst *begin,
              const CallFacts &facts = CallFacts()) {
        active.insert(&fn);
        --budget;
        auto &aa = analyses.getResult<AAManager>(fn);
        const auto &scope = phases.find(&fn)->second;
        for (Instruction &inst : instructions(fn)) {
            auto pos = scope.before.find(&inst);
            if (pos == scope.before.end() || pos->second != begin)
                continue;
            if (auto *load = dyn_cast<LoadInst>(&inst)) {
                AliasResult alias = aa.alias(MemoryLocation::get(load), region);
                if (alias == AliasResult::MustAlias || alias == AliasResult::PartialAlias ||
                    (alias != AliasResult::NoAlias &&
                     getUnderlyingObject(load->getPointerOperand()) ==
                         getUnderlyingObject(region.Ptr)))
                    addAccessEvidence(hint.reads, "load", inst, alias);
                continue;
            }

            Optional<MemoryLocation> dest;
            if (auto *store = dyn_cast<StoreInst>(&inst))
                dest = MemoryLocation::get(store);
            else if (auto *rmw = dyn_cast<AtomicRMWInst>(&inst))
                dest = MemoryLocation::get(rmw);
            else if (auto *cmp = dyn_cast<AtomicCmpXchgInst>(&inst))
                dest = MemoryLocation::get(cmp);
            else if (auto *mem = dyn_cast<AnyMemIntrinsic>(&inst))
                dest = MemoryLocation::getForDest(mem);
            if (dest) {
                AliasResult alias = aa.alias(*dest, region);
                if (alias == AliasResult::NoAlias)
                    continue;
                if (alias == AliasResult::MayAlias &&
                    facts.disjoint(dest->Ptr, aa, region)) {
                    ++hint.disjoint_stores;
                    continue;
                }
                auto &evidence = alias == AliasResult::MayAlias ?
                                 hint.unknowns : hint.writes;
                addAccessEvidence(evidence, inst.getOpcodeName(), inst, alias);
            } else if (auto *call = dyn_cast<CallBase>(&inst)) {
                inspectCall(*call, region, aa, facts);
            } else if (inst.mayWriteToMemory() && !isa<FenceInst>(inst)) {
                unknown(inst, "unresolved-write");
            }
        }
        active.erase(&fn);
    }
};

Value *asBytePointer(IRBuilder<> &builder, Value *value) {
    Type *byte_pointer =
        builder.getInt8PtrTy(value->getType()->getPointerAddressSpace());
    return builder.CreateBitCast(value, byte_pointer);
}

Value *asSize(IRBuilder<> &builder, Value *value, const DataLayout &layout) {
    Type *size_type = layout.getIntPtrType(builder.getContext());
    if (value->getType() == size_type) {
        return value;
    }
    return builder.CreateZExtOrTrunc(value, size_type);
}

void emitRuntimeCall(CallInst &marker, FunctionCallee runtime,
                     const DataLayout &layout, Instruction *at = nullptr) {
    IRBuilder<> builder(at ? at : &marker);
    SmallVector<Value *, 5> args;
    for (unsigned i = 0; i < marker.arg_size(); ++i) {
        Value *value = marker.getArgOperand(i);
        args.push_back(value->getType()->isPointerTy()
                           ? asBytePointer(builder, value)
                           : asSize(builder, value, layout));
    }
    auto *inserted = builder.CreateCall(runtime, args);
    inserted->setDebugLoc(marker.getDebugLoc());
}

// Compute the exclusive end of the last complete line once per invariant
// range. Only non-trapping integer operations move. Never speculate a load
// of the address, length, or region size.
void prepareLimit(HintInfo &hint, FunctionAnalysisManager &fam,
                  const DataLayout &layout) {
    if (hint.classification != Classification::Accepted ||
        hint.boundary != BoundaryProof::RuntimeGuard)
        return;
    auto *marker = hint.marker;
    Value *base = marker->getArgOperand(0);
    Value *bytes = marker->getArgOperand(1);
    Instruction *insert = marker;
    auto &loops = fam.getResult<LoopAnalysis>(*marker->getFunction());
    auto &dt = fam.getResult<DominatorTreeAnalysis>(*marker->getFunction());
    for (Loop *loop = loops.getLoopFor(marker->getParent()); loop;
         loop = loop->getParentLoop()) {
        if (!loop->isLoopInvariant(base) || !loop->isLoopInvariant(bytes))
            break;
        if (BasicBlock *preheader = loop->getLoopPreheader()) {
            auto *at = preheader->getTerminator();
            if (!dt.dominates(base, at) || !dt.dominates(bytes, at))
                break;
            insert = at;
        }
    }
    hint.hoisted = insert != marker;
    IRBuilder<> b(insert);
    auto *word = layout.getIntPtrType(b.getContext());
    auto *start = b.CreatePtrToInt(base, word);
    auto *end = b.CreateAdd(start, asSize(b, bytes, layout), "cmdp.region.end");
    auto *limit = b.CreateAnd(end, ~(CacheLineSize - 1), "cmdp.lines.end");
    // No nonempty, non-wrapping request can end at or below zero.
    hint.guard_limit = b.CreateSelect(b.CreateICmpUGE(end, start), limit,
                                      ConstantInt::get(word, 0), "cmdp.limit");
}

void emitGuardedHint(HintInfo &hint, FunctionCallee runtime, const DataLayout &layout) {
    auto &marker = *hint.marker;
    if (hint.boundary == BoundaryProof::Inside) {
        emitRuntimeCall(marker, runtime, layout);
        return;
    }

    IRBuilder<> b(&marker);
    auto *word = layout.getIntPtrType(b.getContext());
    auto *base = b.CreatePtrToInt(marker.getArgOperand(0), word);
    auto *address = b.CreatePtrToInt(marker.getArgOperand(2), word);
    auto *size = asSize(b, marker.getArgOperand(3), layout);
    auto *first = b.CreateAnd(address, ~(CacheLineSize - 1), "cmdp.first");
    auto *end = b.CreateAdd(address, size, "cmdp.request.end");
    // end > address handles zero and wraparound. Testing the exclusive
    // end against the aligned limit avoids rounding every request up.
    auto *valid = b.CreateAnd(b.CreateICmpUGE(first, base),
                              b.CreateICmpUGT(end, address));
    auto *fits = b.CreateAnd(valid, b.CreateICmpULE(end, hint.guard_limit));
    auto *then_term = SplitBlockAndInsertIfThen(fits, &marker, false);
    emitRuntimeCall(marker, runtime, layout, then_term);
}

StringRef groupStatus(const RegionGroup &group, ArrayRef<HintInfo> hints) {
    bool accepted = false, rejected = false, unknown = false;
    for (unsigned i : group.hint_indices) {
        accepted |= hints[i].classification == Classification::Accepted;
        rejected |= hints[i].classification == Classification::Rejected;
        unknown |= hints[i].classification == Classification::Unknown;
    }
    if (accepted && (rejected || unknown))
        return "MIXED";
    return accepted ? "ACCEPTED" : (rejected ? "REJECTED" : "UNKNOWN");
}

void writeEvidence(
    raw_ostream &report,
    StringRef label,
    ArrayRef<Evidence> evidence) {
    report << "    " << label << ": " << evidence.size() << "\n";
    for (const Evidence &item : evidence) {
        report << "      - " << item.kind << " at " << item.location
               << " (" << item.detail << ")\n";
    }
}

void writeReport(
    Module &module,
    const StringMap<RegionGroup> &groups,
    ArrayRef<HintInfo> hints) {
    const char *report_path = std::getenv("CMDP_REPORT");
    if (report_path == nullptr || report_path[0] == '\0') {
        return;
    }

    std::error_code error;
    raw_fd_ostream report(report_path, error, sys::fs::OF_Text);
    if (error) {
        errs() << "CMDP: cannot write report " << report_path << ": "
               << error.message() << "\n";
        return;
    }

    report << "CMD-P LLVM proof report\n";
    report << "module: " << module.getModuleIdentifier() << "\n";
    report << "analysis: whole registered region, issuing thread and callees, LLVM AA/ModRef\n\n";

    for (const auto &entry : groups) {
        const RegionGroup &group = entry.second;
        report << "Region " << entry.first() << ": "
               << groupStatus(group, hints) << "\n";
        report << "  registration_markers: " << group.candidates.size()
               << "\n";
        for (CallInst *candidate : group.candidates) {
            report << "    - " << sourceLocation(*candidate)
                   << " base=" << operandText(candidate->getArgOperand(0))
                   << " size=" << operandText(candidate->getArgOperand(1))
                   << "\n";
        }
        report << "  lifetime_end_markers: "
               << group.lifetime_ends.size() << "\n";
        for (CallInst *end : group.lifetime_ends) {
            report << "    - " << sourceLocation(*end) << "\n";
        }
        report << "  inserted_register_calls: "
               << group.registers.size() << "\n";
        report << "  inserted_unregister_calls: "
               << group.unregisters.size()
               << "\n";
        report << "  hint_sites: " << group.hint_indices.size() << "\n";
        for (unsigned index : group.hint_indices) {
            const HintInfo &hint = hints[index];
            report << "  - hint at " << sourceLocation(*hint.marker) << ": "
                   << classificationName(hint.classification) << "\n";
            report << "    reason: " << hint.reason << "\n";
            report << "    phase_context: "
                   << (hint.in_phase ? "proven-in-phase" : "unknown")
                   << "\n";
            report << "    boundary: " << boundaryName(hint.boundary)
                   << "\n";
            if (hint.guard_limit)
                report << "    guard_region_limit: "
                       << (hint.hoisted ? "loop-preheader" : "at-hint") << "\n";
            report << "    region_base: "
                   << operandText(hint.marker->getArgOperand(0)) << "\n";
            report << "    region_size: "
                   << operandText(hint.marker->getArgOperand(1)) << "\n";
            if (hint.device_registration)
                report << "    device: " << (isCallTo(*hint.marker, FidMarker) ? "fid16-256B" :
                    isCallTo(*hint.marker, VaMarker) ? "va8-lines" : "scalar-bytes") << "\n";
            report << "    hint_address: "
                   << operandText(hint.marker->getArgOperand(2)) << "\n";
            report << "    hint_size: "
                   << operandText(hint.marker->getArgOperand(3)) << "\n";
            for (const auto &origin : hint.origins)
                report << "    phase: " << origin.first << " registration: "
                       << origin.second << "\n";
            writeEvidence(report, "reads", hint.reads);
            report << "    disjoint_stores: " << hint.disjoint_stores << "\n";
            writeEvidence(report, "resolved_callbacks", hint.callbacks);
            writeEvidence(report, "writes", hint.writes);
            writeEvidence(report, "unresolved", hint.unknowns);
            report << "    inserted_hint_calls: "
                   << (hint.classification == Classification::Accepted ? 1
                                                                       : 0)
                   << "\n";
        }
        report << "\n";
    }

    report << "Safety scope\n";
    report << "- Every emitted hint requires a live matching identifier, base and size.\n";
    report << "- The proof covers the entire region during each accepted phase.\n";
    report << "- Cache-line containment is static or compiler-guarded.\n";
    report << "- The application excludes writers in other threads, processes and devices.\n";
}

// An SSA handle is valid only in the phase owner's function. Inline small
// hint helpers before this pass. Keep unsupported cases suppressed, including
// a helper shared between two owners. The software backend still examines
// all interprocedural contexts.
bool singleDeviceScope(Function &fn, CallInst *reg, CallInst *begin) {
    for (Instruction &inst : instructions(fn))
        if (auto *call = dyn_cast<CallBase>(&inst)) {
            if ((isCallTo(*call, RegionMarker) && call != reg) ||
                (isCallTo(*call, PhaseBegin) && call != begin))
                return false;
        }
    return true;
}

class CmdPModulePass : public PassInfoMixin<CmdPModulePass> {
    bool device;

  public:
    explicit CmdPModulePass(bool device) : device(device) {}

    // Binding checks the exact declared range, format and worker slot once.
    // Keep all five marker operands intact until the proof report is written.
    static void lowerDevice(Module &module, StringMap<RegionGroup> &groups,
                            MutableArrayRef<HintInfo> hints) {
        const auto &layout = module.getDataLayout();
        if (layout.getPointerSizeInBits() != 64 || !layout.isLittleEndian())
            report_fatal_error("cmdp-device requires a 64-bit little-endian target");
        DenseMap<CallInst *, unsigned> formats;
        for (auto &hint : hints) {
            if (hint.classification != Classification::Accepted) continue;
            formats[hint.device_registration] |= isCallTo(*hint.marker, FidMarker) ? 2 : 1;
        }
        for (auto &hint : hints) {
            if (hint.classification != Classification::Accepted ||
                formats.lookup(hint.device_registration) != 3) continue;
            hint.classification = Classification::Unknown;
            hint.reason = "cannot mix FID1 and VA commands in a registration";
            auto &group = groups[markerName(*hint.marker, 4)];
            group.registers.erase(hint.device_registration);
            // Device owners have just one registration. Other functions
            // can legitimately use the same ID.
            for (auto *end : group.lifetime_ends)
                if (end->getFunction() == hint.device_registration->getFunction())
                    group.unregisters.erase(end);
        }
        writeReport(module, groups, hints);
        auto &ctx = module.getContext();
        auto *ptr = Type::getInt8PtrTy(ctx);
        auto *size = layout.getIntPtrType(ctx);
        auto *nothing = Type::getVoidTy(ctx);
        auto acquire = module.getOrInsertFunction("cmdp_device_acquire", ptr,
                                                   ptr, size, ptr, Type::getInt32Ty(ctx));
        auto release = module.getOrInsertFunction("cmdp_device_release", nothing, ptr, size, ptr);
        DenseMap<CallInst *, Value *> handles;
        for (auto &pair : formats) {
            if (pair.second == 3) continue;
            CallInst *reg = pair.first;
            IRBuilder<> b(reg);
            handles[reg] = b.CreateCall(acquire, {
                asBytePointer(b, reg->getArgOperand(0)), asSize(b, reg->getArgOperand(1), layout),
                asBytePointer(b, reg->getArgOperand(2)), b.getInt32(pair.second)}, "cmdp.slot");
        }
        for (auto &hint : hints) {
            CallInst *m = hint.marker;
            if (hint.classification == Classification::Accepted) {
                const char *name = isCallTo(*m, VaMarker) ? "cmdp_lower_va8" :
                                   isCallTo(*m, FidMarker) ? "cmdp_lower_fid16" :
                                   "cmdp_lower_scalar";
                auto fn = module.getOrInsertFunction(name, nothing, ptr, ptr, size, ptr, size);
                IRBuilder<> b(m);
                b.CreateCall(fn, {handles.lookup(hint.device_registration),
                    asBytePointer(b, m->getArgOperand(0)), asSize(b, m->getArgOperand(1), layout),
                    asBytePointer(b, m->getArgOperand(2)), asSize(b, m->getArgOperand(3), layout)});
            }
            m->eraseFromParent();
        }
        for (auto &entry : groups) {
            auto &g = entry.second;
            for (auto *reg : g.candidates) reg->eraseFromParent();
            for (auto *end : g.lifetime_ends) {
                if (g.unregisters.count(end)) emitRuntimeCall(*end, release, layout);
                end->eraseFromParent();
            }
        }
    }

    PreservedAnalyses run(Module &module, ModuleAnalysisManager &analyses) {
        SmallVector<HintInfo, 4> hints;
        StringMap<RegionGroup> groups;
        Scopes phases;
        Callers callers;
        SmallPtrSet<Function *, 16> controls;
        SmallVector<Function *> pending;

        for (Function &function : module) {
            if (!function.isDeclaration()) {
                phases[&function] = traceScope(function);
            }
            for (Instruction &instruction : instructions(function)) {
                auto *call_base = dyn_cast<CallBase>(&instruction);
                if (call_base == nullptr) {
                    continue;
                }
                Function *callee = calledFunction(*call_base);
                if (callee != nullptr && !callee->isDeclaration()) {
                    callers[callee].push_back(call_base);
                }
                if (isCmdPControlCall(*call_base) && !isHint(*call_base))
                    pending.push_back(&function);
                auto *call = dyn_cast<CallInst>(call_base);
                if (call == nullptr) {
                    continue;
                }
                if (isCallTo(*call, RegionMarker)) {
                    std::string name = markerName(*call, 2);
                    groups[name].candidates.push_back(call);
                } else if (isCallTo(*call, RegionEndMarker)) {
                    std::string name = markerName(*call, 2);
                    groups[name].lifetime_ends.push_back(call);
                } else if (isHint(*call)) {
                    std::string name = markerName(*call, 4);
                    unsigned index = hints.size();
                    hints.push_back({call});
                    groups[name].hint_indices.push_back(index);
                }
            }
        }

        // Any reachable nested phase or registration could invalidate the
        // caller's state even if that callee cannot modify this data buffer.
        if (groups.empty())
            return PreservedAnalyses::all();
        while (!pending.empty()) {
            Function *fn = pending.pop_back_val();
            if (controls.insert(fn).second)
                for (CallBase *call : callers[fn])
                    pending.push_back(call->getFunction());
        }

        // Reject both sides of a nested phase, even through helper calls.
        // The owner of an inner phase cannot rely on its local CFG alone.
        SmallPtrSet<Function *, 16> reached_in_phase;
        for (auto &entry : callers) {
            for (CallBase *call : entry.second) {
                const auto &scope = phases.find(call->getFunction())->second;
                if (scope.before.lookup(call) || !scope.error.empty()) {
                    pending.push_back(entry.first);
                    break;
                }
            }
        }
        while (!pending.empty()) {
            Function *fn = pending.pop_back_val();
            if (!controls.count(fn) || !reached_in_phase.insert(fn).second)
                continue;
            for (Instruction &inst : instructions(fn))
                if (auto *call = dyn_cast<CallBase>(&inst))
                    if (Function *callee = calledFunction(*call))
                        pending.push_back(callee);
        }
        for (Function *fn : reached_in_phase)
            if (phases[fn].has_markers)
                phases[fn].error = "phase can be nested through a caller";

        auto &fam = analyses.getResult<FunctionAnalysisManagerModuleProxy>(module)
                        .getManager();
        for (auto &entry : groups) {
            RegionGroup &group = entry.second;
            Scopes lifetimes;
            for (auto *candidate : group.candidates) {
                Function *fn = candidate->getFunction();
                if (!lifetimes.count(fn))
                    lifetimes[fn] = traceScope(*fn, &phases.find(fn)->second, entry.first());
            }

            for (unsigned index : group.hint_indices) {
                HintInfo &hint = hints[index];
                auto *marker = hint.marker;
                SmallVector<Context, 2> contexts;
                ContextAnalysis analysis(callers, phases, lifetimes);
                bool scalar = isCallTo(*marker, HintMarker);
                hint.boundary = scalar ? proveBoundary(*marker, module.getDataLayout())
                                       : BoundaryProof::RuntimeGuard;
                std::string error = entry.first().empty()
                    ? "region identifier must be a nonempty constant"
                    : analysis.resolve(*marker, marker->getArgOperand(0),
                                       marker->getArgOperand(1), contexts);
                if (!error.empty() || contexts.empty()) {
                    hint.reason = error.empty() ? "no phase owner" : error;
                    hint.unknowns.push_back({"phase-or-lifetime", sourceLocation(*marker),
                                             hint.reason});
                    continue;
                }
                hint.in_phase = true;
                if (!device && !scalar) {
                    hint.reason = "packet annotations require cmdp-device";
                    continue;
                }
                if (device) {
                    auto *reg = contexts.front().registration;
                    // A loop around the phase or declaration could reuse
                    // the handle after a write or release. Loops *inside*
                    // a phase are the usual case and remain eligible.
                    auto &loops = fam.getResult<LoopAnalysis>(*reg->getFunction());
                    if (contexts.size() != 1 || reg->getFunction() != marker->getFunction() ||
                        loops.getLoopFor(reg->getParent()) ||
                        loops.getLoopFor(contexts.front().phase->getParent()) ||
                        !singleDeviceScope(*marker->getFunction(), reg, contexts.front().phase)) {
                        hint.reason = "device requires one local registration and phase";
                        continue;
                    }
                    hint.device_registration = reg;
                }
                if (hint.boundary == BoundaryProof::Outside) {
                    hint.classification = Classification::Rejected;
                    hint.reason = "hinted cache line is outside the candidate region";
                    continue;
                }

                for (const auto &ctx : contexts) {
                    auto *reg = ctx.registration;
                    checkLifetime(hint, ctx, lifetimes.find(reg->getFunction())->second,
                                  phases.find(reg->getFunction())->second, fam);
                    auto region = fullRegion(reg->getArgOperand(0), reg->getArgOperand(1));
                    hint.origins.push_back({sourceLocation(*ctx.phase), sourceLocation(*reg)});
                    PhaseEffects effects(fam, phases, controls, hint);
                    size_t previous = hint.reads.size();
                    effects.scan(*ctx.phase->getFunction(), region, ctx.phase);
                    if (hint.reads.size() == previous)
                        hint.unknowns.push_back({"missing-region-read",
                                                 sourceLocation(*ctx.phase),
                                                 "no confirmed region read"});
                }
                if (!hint.writes.empty()) {
                    hint.classification = Classification::Rejected;
                    hint.reason = "a reachable write overlaps the registered region";
                } else if (!hint.unknowns.empty()) {
                    hint.reason = "could not prove the region read-only for the entire phase";
                } else {
                    hint.classification = Classification::Accepted;
                    hint.reason = "matched lifetime and read-only region on all phase paths";
                    for (const auto &ctx : contexts) {
                        auto *reg = ctx.registration;
                        group.registers.insert(reg);
                        for (auto *end : lifetimes[reg->getFunction()].ends[reg])
                            group.unregisters.insert(end);
                    }
                }
            }
        }

        if (device) {
            lowerDevice(module, groups, hints);
            return PreservedAnalyses::none();
        }

        // Do this before splitting any blocks so LoopInfo remains valid.
        for (HintInfo &hint : hints)
            prepareLimit(hint, fam, module.getDataLayout());
        writeReport(module, groups, hints);

        LLVMContext &context = module.getContext();
        Type *byte_pointer = Type::getInt8PtrTy(context);
        Type *size_type = module.getDataLayout().getIntPtrType(context);
        Type *nothing = Type::getVoidTy(context);
        auto *registration = FunctionType::get(
            nothing, {byte_pointer, size_type, byte_pointer}, false);
        auto *request = FunctionType::get(
            nothing, {byte_pointer, size_type, byte_pointer, size_type, byte_pointer}, false);
        auto register_call = module.getOrInsertFunction("cmdp_register_region", registration);
        auto unregister_call = module.getOrInsertFunction("cmdp_unregister_region", registration);
        auto hint_call = module.getOrInsertFunction("cmdp_hint_region", request);

        for (auto &entry : groups) {
            RegionGroup &group = entry.second;
            for (CallInst *candidate : group.candidates) {
                if (group.registers.count(candidate))
                    emitRuntimeCall(*candidate, register_call, module.getDataLayout());
                candidate->eraseFromParent();
            }
            for (CallInst *end : group.lifetime_ends) {
                if (group.unregisters.count(end))
                    emitRuntimeCall(*end, unregister_call, module.getDataLayout());
                end->eraseFromParent();
            }
        }
        for (HintInfo &hint : hints) {
            if (hint.classification == Classification::Accepted) {
                emitGuardedHint(hint, hint_call, module.getDataLayout());
            }
            hint.marker->eraseFromParent();
        }

        return PreservedAnalyses::none();
    }
};

}  // namespace

extern "C" LLVM_ATTRIBUTE_WEAK PassPluginLibraryInfo llvmGetPassPluginInfo() {
    return {
        LLVM_PLUGIN_API_VERSION,
        "CmdPPass",
        LLVM_VERSION_STRING,
        [](PassBuilder &builder) {
            builder.registerPipelineParsingCallback(
                [](StringRef name, ModulePassManager &manager,
                   ArrayRef<PassBuilder::PipelineElement>) {
                    if (name != "cmdp" && name != "cmdp-device") {
                        return false;
                    }
                    manager.addPass(CmdPModulePass(name == "cmdp-device"));
                    return true;
                });
        }};
}
