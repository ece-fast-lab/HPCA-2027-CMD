set -euo pipefail
sudo pqos -R
sudo pqos -e "llc@0:2=0x1FFE"
sudo pqos -a "llc:2=8-31"

sudo pqos -e "llc@0:3=0x6000"
sudo pqos -a "llc:3=0-7"

