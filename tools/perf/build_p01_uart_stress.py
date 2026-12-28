#!/usr/bin/env python3
"""Build the USART1 stress fixture from a temporary copy of p01."""
import argparse
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


DEFAULT_SOURCE = Path("/home/dbb/Workspace/STM32/old/f103/p01")
FIXTURE_SOURCE = Path(__file__).with_name("p01_uart_stress.c")
PROJECT_ENTRIES = ("Core", "Drivers", "Makefile", "STM32F103xx_FLASH.ld", "startup_stm32f103xb.s")


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Expected exactly one occurrence of {old!r} in p01")
    return text.replace(old, new)


def patch_main(path):
    text = path.read_text()
    begin = text.index("    while (1) {")
    end_marker = text.index("/* USER CODE END 3 */", begin)
    end = re.search(r"^}", text[end_marker:], re.M)
    if end is None:
        raise ValueError("Could not find the end of p01 main()")
    text = (text[:begin] + "    extern void stress_run(void);\n    stress_run();\n"
            + text[end_marker + end.start():])
    # HSI/2 × 16 keeps the clock identical to the previous 64 MHz fixture.
    text = replace_once(text, "RCC_PLL_NONE;",
                        "RCC_PLL_ON;\n    RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSI_DIV2;\n"
                        "    RCC_OscInitStruct.PLL.PLLMUL = RCC_PLL_MUL16;")
    text = replace_once(text, "RCC_SYSCLKSOURCE_HSI;", "RCC_SYSCLKSOURCE_PLLCLK;")
    text = replace_once(text, "APB1CLKDivider = RCC_HCLK_DIV1;", "APB1CLKDivider = RCC_HCLK_DIV2;")
    path.write_text(replace_once(text, "FLASH_LATENCY_0", "FLASH_LATENCY_2"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="path to the p01 project")
    source = parser.parse_args().source
    work = Path(tempfile.mkdtemp(prefix="p01-uart-"))
    print(work, flush=True)
    for entry in PROJECT_ENTRIES:
        src = source / entry
        if src.is_dir():
            shutil.copytree(src, work / entry)
        else:
            shutil.copyfile(src, work / entry)

    patch_main(work / "Core/Src/main.c")
    shutil.copyfile(FIXTURE_SOURCE, work / "Core/Src/uart_stress.c")
    makefile = work / "Makefile"
    makefile.write_text(replace_once(makefile.read_text(), "C_SOURCES =  ",
                                     "C_SOURCES = Core/Src/uart_stress.c "))

    with (work / "build.log").open("w") as log:
        result = subprocess.run(["make", "-j4"], cwd=work, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        print((work / "build.log").read_text()[-3000:])
        raise SystemExit(result.returncode)

    symbols = subprocess.run(["arm-none-eabi-nm", "-n", "-S", str(work / "build/p01.elf")],
                             capture_output=True, text=True, check=True).stdout
    (work / "symbols").write_text(symbols)
    stats = next(line.split() for line in symbols.splitlines() if line.endswith(" stress_stats"))
    address, size = int(stats[0], 16), int(stats[1], 16)
    if size != 44:
        raise ValueError(f"Unexpected stress_stats size {size}")
    print(f"stress_stats 0x{address:08x} ({size} bytes), use --stats 0x{address:08x} --stats-version 2")


if __name__ == "__main__":
    main()
