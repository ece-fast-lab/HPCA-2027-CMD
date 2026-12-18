# Check the SNC-2 topology used by the CMD-C campaign.
check_fig11_platform() {
    local release
    release=$(uname -r)
    (( EUID == 0 )) || { echo 'Migration setup requires root' >&2; return 1; }
    case $release in
        6.11.0-mig-offload-no-dbg-snc-dsa-baseline-edabd715f) ;;
        6.11.0-mig-offload-no-dbg-snc-cxl-node-1fe7335b4|6.11.0-mig-offload-no-dbg-snc-type2-ab)
            [[ $(cat /proc/cxl_buffer_node) == 2 ]] || {
                echo 'Migration experiments require CXL buffer node 2' >&2; return 1;
            } ;;
        *) echo "Unsupported migration kernel: $release" >&2; return 1 ;;
    esac
    if [[ $release == 6.11.0-mig-offload-no-dbg-snc-type2-ab ]]; then
        [[ -r /proc/type2_migrate_opts && -r /proc/type2_migrate_stats ]] || {
            echo 'Missing Type2 A+B controls' >&2; return 1;
        }
    fi
    local nodes=/sys/devices/system/node
    [[ $(<"$nodes/online") == 0-2 && -n $(<"$nodes/node0/cpulist") &&
       -n $(<"$nodes/node1/cpulist") && -d /sys/devices/system/cpu/cpu31/node1 && -z $(<"$nodes/node2/cpulist") ]] || {
        echo 'Migration experiments require SNC-2 with CPU 31 on DRAM node 1 and CPU-less CXL node 2' >&2
        return 1
    }
}
