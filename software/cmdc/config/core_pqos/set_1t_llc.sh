set -euo pipefail
sudo pqos -R
sudo pqos -e "llc@0:1=0x4000"
sudo pqos -a "llc:1=0"

sudo pqos -e "llc@0:2=0x3FFE"
sudo pqos -a "llc:2=1-31"

