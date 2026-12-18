# Compile one library per source list, then use its optimized testbenches read-only.
set root $env(CMDP_SIM)
set group $env(CMDP_GROUP)
set tops $env(CMDP_TOPS)
set test $env(CMDP_TEST)
set libs {}
if {$group ne "unit"} {
    set libs {-L altera_mf_ver -L altera_lnsim_ver}
}

if {$test eq ""} {
    vlib work
    vmap work work
    set files [open [file join $root $group sources.f] r]
    set sources {}
    while {[gets $files path] >= 0} {
        lappend sources [file normalize [file join $root $path]]
    }
    close $files
    vlog -sv -work work {*}$sources
    foreach top $tops {
        vopt -noincr {*}$libs work.$top -o ${top}_opt
    }
} else {
    set top [lindex $tops 0]
    vsim -lib work {*}$libs ${top}_opt +$test -wlf /dev/null
    run -all
    quit -sim
}
