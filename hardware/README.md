# CMD hardware

The [Quartus project](hardware/) contains the Type2 page copy and cache-line push logic. See the [RTL guide](docs/design.md) and [CMD-P register reference](docs/registers.md). For measurements on the prepared FPGA, use the [AE guide](../AE_README.md).

## Run the CMD-P simulations

Start at the artifact root. Use Python 3 and put Questa’s `vsim` on `PATH`. The integration, ATC and AXI suites also require `altera_mf_ver` and `altera_lnsim_ver`.

List the [69 tests](simulation/cases.txt), run two smoke tests or run all suites with four parallel simulations.

```sh
python3 hardware/simulation/run.py --suite all --list
python3 hardware/simulation/run.py
python3 hardware/simulation/run.py --suite all -j 4
```

Logs and work libraries appear in `hardware/simulation/build/`.

## Open the FPGA project

Use a case-sensitive filesystem and Quartus Prime Pro 25.3 with Agilex 7 and R-Tile CXL IP support. Put `qsys-generate` and `quartus` on `PATH`. From the artifact root, generate the 31 IP blocks and open the project.

```sh
python3 hardware/hardware/generate_ip.py
(cd hardware/hardware && quartus cxltyp2_ed.qpf)
```

Target the Agilex 7 R1BES board (`AGIB027R29A1E2VR3`) with top-level entity `cxltyp2_ed`. Check the 400 MHz target in the timing report after each fit.

See the vendor notices in the Intel and Altera design files, protected HDL and IP configurations.
