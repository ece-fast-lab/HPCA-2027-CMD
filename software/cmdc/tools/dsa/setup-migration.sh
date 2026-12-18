#!/bin/bash
# SPDX-License-Identifier: GPL-2.0
# Configure unused IDXD resources for the kernel migration copy provider.
set -euo pipefail
shopt -s nullglob

sysfs=/sys/bus/dsa/devices
apply=0
list_only=0
chunk_pages=16
wq_size=0
requested_max_batch_size=0
devices=()
declare -A planned_wq planned_group planned_engines

usage()
{
	cat <<'EOF'
Usage: setup-migration.sh --list
       setup-migration.sh --device dsaN [--device dsaM ...] [options]

Options:
  --list             Show discovered DSA devices, locality and queue state.
  --device NAME      Explicitly select a device; may be repeated.
  --chunk-pages N    Match idxd_migrate.chunk_pages (1..128; default 16).
  --wq-size N        Queue entries (default ceil(512 / chunk-pages)).
  --max-batch-size N Maximum children per hardware BATCH (power of two).
                     Default: round chunk-pages up to a power of two, min 2.
                     Use 512 to support mode 4 outer batches through 512.
  --apply            Configure and enable the selected resources as root.
  --help             Show this help.

Without --apply, print the configuration commands without executing them.
Each device must be disabled and have no clients or enabled work queues.
Use one unused queue, one unused group and all currently unassigned engines;
leave existing disabled configurations intact. No device or queue is disabled.
Load idxd_migrate with the matching chunk_pages value before using --apply.
EOF
}

die()
{
	printf 'setup-migration: %s\n' "$*" >&2
	exit 1
}

read_attr()
{
	local value
	[[ -r $1 ]] || die "cannot read $1 (load idxd and check this kernel's sysfs ABI)"
	IFS= read -r value < "$1" || [[ -n $value ]]
	printf '%s' "$value"
}

read_uint()
{
	local value
	value=$(read_attr "$1")
	[[ $value =~ ^[0-9]+$ ]] || die "invalid numeric attribute $1: $value"
	printf '%s' "$((10#$value))"
}

positive_arg()
{
	[[ $2 =~ ^[0-9]+$ && ${#2} -le 6 ]] || die "$1 needs a positive integer"
	((10#$2 > 0)) || die "$1 must be positive"
}

while (($#)); do
	case $1 in
	--list) list_only=1; shift ;;
	--apply) apply=1; shift ;;
	--device)
		(($# >= 2)) || die "--device needs a device name"
		[[ $2 =~ ^dsa[0-9]+$ ]] || die "invalid DSA device name: $2"
		for device in "${devices[@]}"; do
			[[ $device != "$2" ]] || die "duplicate device: $2"
		done
		devices+=("$2")
		shift 2
		;;
	--chunk-pages|--wq-size|--max-batch-size)
		(($# >= 2)) || die "$1 needs a value"
		positive_arg "$1" "$2"
		case $1 in
		--chunk-pages) chunk_pages=$((10#$2)) ;;
		--wq-size) wq_size=$((10#$2)) ;;
		--max-batch-size) requested_max_batch_size=$((10#$2)) ;;
		esac
		shift 2
		;;
	--help|-h) usage; exit 0 ;;
	*) die "unknown option: $1" ;;
	esac
done

((chunk_pages <= 128)) || die "--chunk-pages must be in 1..128"
minimum_size=$(((512 + chunk_pages - 1) / chunk_pages))
((wq_size)) || wq_size=$minimum_size
((wq_size >= minimum_size)) ||
	die "--wq-size must be at least $minimum_size for 512 pages at chunk_pages=$chunk_pages"
# IDXD requires a batch limit of at least two, even for MEMMOVE-only chunks.
max_batch_size=2
while ((max_batch_size < chunk_pages)); do
	max_batch_size=$((max_batch_size * 2))
done
if ((requested_max_batch_size)); then
	(( (requested_max_batch_size & (requested_max_batch_size - 1)) == 0 )) ||
		die "--max-batch-size must be a power of two"
	((requested_max_batch_size >= max_batch_size)) ||
		die "--max-batch-size must be at least $max_batch_size for chunk_pages=$chunk_pages"
	max_batch_size=$requested_max_batch_size
fi

list_devices()
{
	local path device id queue
	local found=0
	printf '%-9s %-8s %-12s %-8s %-9s\n' DEVICE NUMA STATE CLIENTS CAPACITY
	for path in "$sysfs"/dsa[0-9]*; do
		device=${path##*/}
		[[ $device =~ ^dsa[0-9]+$ ]] || continue
		found=1
		id=${device#dsa}
		printf '%-9s %-8s %-12s %-8s %-9s\n' "$device" \
			"$(read_attr "$path/numa_node")" "$(read_attr "$path/state")" \
			"$(read_attr "$path/clients")" "$(read_attr "$path/max_work_queues_size")"
		for queue in "$sysfs"/wq"$id".*; do
			printf '  %-12s state=%s clients=%s group=%s size=%s driver=%s\n' \
				"${queue##*/}" "$(read_attr "$queue/state")" \
				"$(read_attr "$queue/clients")" "$(read_attr "$queue/group_id")" \
				"$(read_attr "$queue/size")" "$(read_attr "$queue/driver_name")"
		done
	done
	((found)) || printf 'No DSA devices found under %s; load idxd on the target host.\n' "$sysfs"
}

if ((list_only)); then
	((!apply && ${#devices[@]} == 0)) || die "use --list separately from configuration"
	list_devices
	exit 0
fi
((${#devices[@]})) || { usage; die "select devices explicitly with --device, or use --list"; }

check_inactive()
{
	local device=$1 path id queue state
	path=$sysfs/$device
	id=${device#dsa}
	[[ -d $path ]] || die "$device does not exist; inspect --list first"
	state=$(read_attr "$path/state")
	[[ $state == disabled ]] || die "$device is $state; refusing to reconfigure it"
	[[ $(read_uint "$path/clients") == 0 ]] || die "$device has active clients"
	[[ $(read_uint "$path/configurable") == 1 ]] || die "$device is not configurable"
	for queue in "$sysfs"/wq"$id".*; do
		state=$(read_attr "$queue/state")
		[[ $state == disabled ]] || die "${queue##*/} is $state; refusing to reconfigure $device"
		[[ $(read_uint "$queue/clients") == 0 ]] || die "${queue##*/} has active clients"
		[[ ! -L $queue/driver ]] || die "${queue##*/} is already bound to a driver"
	done
}

plan_device()
{
	local device=$1 id queue group engine group_id path
	local chosen_queue= chosen_group= engines= used_size=0 queue_size
	local -A used_groups=()
	id=${device#dsa}
	path=$sysfs/$device
	check_inactive "$device"
	(( $(read_uint "$path/max_transfer_size") >= 4096 )) ||
		die "$device cannot transfer 4096 bytes"
	(( $(read_uint "$path/max_batch_size") >= max_batch_size )) ||
		die "$device cannot support max_batch_size=$max_batch_size"
	for queue in "$sysfs"/wq"$id".*; do
		group_id=$(read_attr "$queue/group_id")
		queue_size=$(read_uint "$queue/size")
		used_size=$((used_size + queue_size))
		if [[ $group_id != -1 ]]; then
			used_groups["$group_id"]=1
		elif [[ -z $chosen_queue && $queue_size == 0 &&
			-z $(read_attr "$queue/name") && -z $(read_attr "$queue/driver_name") ]]; then
			chosen_queue=${queue##*/}
		fi
	done
	[[ -n $chosen_queue ]] || die "$device has no unused, unnamed work queue"
	((used_size + wq_size <= $(read_uint "$path/max_work_queues_size"))) ||
		die "$device lacks $wq_size free queue entries; existing queues consume $used_size"
	for engine in "$sysfs"/engine"$id".*; do
		group_id=$(read_attr "$engine/group_id")
		if [[ $group_id == -1 ]]; then
			engines+="${engine##*/} "
		else
			used_groups["$group_id"]=1
		fi
	done
	[[ -n $engines ]] || die "$device has no unassigned engines"
	for group in "$sysfs"/group"$id".*; do
		group_id=${group##*.}
		if [[ -z ${used_groups[$group_id]:-} ]]; then
			chosen_group=$group_id
			break
		fi
	done
	[[ -n $chosen_group ]] || die "$device has no unused group"
	planned_wq["$device"]=$chosen_queue
	planned_group["$device"]=$chosen_group
	planned_engines["$device"]=$engines
}

# Validate every selected device before making any configuration changes.
for device in "${devices[@]}"; do
	plan_device "$device"
done
if ((apply)); then
	((EUID == 0)) || die "--apply requires root"
	command -v accel-config >/dev/null || die "accel-config is not installed"
	[[ -d /sys/bus/dsa/drivers/migrate ]] || die "load idxd_migrate before --apply"
	loaded_chunk=$(read_uint /sys/module/idxd_migrate/parameters/chunk_pages)
	((loaded_chunk == chunk_pages)) ||
		die "idxd_migrate uses chunk_pages=$loaded_chunk; pass the matching --chunk-pages value"
else
	printf 'Dry run: configuration commands below are not executed.\n'
fi

run()
{
	printf '  '
	printf '%q ' "$@"
	printf '\n'
	if ((apply)); then
		"$@" || die "command failed; partial configuration is retained for inspection (no automatic disabling)"
	fi
}

for device in "${devices[@]}"; do
	# Recheck availability immediately before this device's configuration.
	old_wq=${planned_wq[$device]}
	old_group=${planned_group[$device]}
	old_engines=${planned_engines[$device]}
	plan_device "$device"
	[[ ${planned_wq[$device]} == "$old_wq" && ${planned_group[$device]} == "$old_group" &&
		${planned_engines[$device]} == "$old_engines" ]] ||
		die "$device resources changed during planning; rerun after other configuration activity stops"
	printf '%s: NUMA node %s, %s, group %s, %s entries, chunk_pages=%s, max_batch_size=%s\n' \
		"$device" "$(read_attr "$sysfs/$device/numa_node")" "$old_wq" "$old_group" \
		"$wq_size" "$chunk_pages" "$max_batch_size"
	read -r -a engines <<< "$old_engines"
	for engine in "${engines[@]}"; do
		run accel-config config-engine "$device/$engine" "--group-id=$old_group"
	done
	run accel-config config-wq "$device/$old_wq" "--group-id=$old_group" \
		--mode=dedicated --type=kernel --driver-name=migrate \
		"--name=migrate-$device" "--wq-size=$wq_size" --priority=10 \
		--block-on-fault=0 "--max-batch-size=$max_batch_size" --max-transfer-size=4096
	run accel-config enable-device "$device"
	run accel-config enable-wq "$device/$old_wq"
	if ((apply)); then
		[[ $(read_attr "$sysfs/$old_wq/state") == enabled ]] || die "$old_wq did not become enabled"
		[[ $(readlink -f "$sysfs/$old_wq/driver") == /sys/bus/dsa/drivers/migrate ]] ||
			die "$old_wq did not bind to the migrate driver"
	fi
done
