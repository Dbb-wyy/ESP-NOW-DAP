from pathlib import Path
import tempfile, shutil, subprocess
source=Path('/home/dbb/Workspace/STM32/old/f103/p01')
work=Path(tempfile.mkdtemp(prefix='p01-uart-'))
for entry in ('Core','Drivers','Makefile','STM32F103xx_FLASH.ld','startup_stm32f103xb.s'):
 src=source/entry
 if src.is_dir(): shutil.copytree(src,work/entry)
 else: shutil.copyfile(src,work/entry)
main=work/'Core/Src/main.c'
s=main.read_text()
a=s.index('    while (1) {')
b=s.index('  /* USER CODE END 3 */',a) if '  /* USER CODE END 3 */' in s[a:] else s.index('        /* USER CODE END 3 */',a)
# Replace the entire generated loop, leaving the main function's closing brace.
import re
m=re.search(r'^}',s[b:],re.M)
s=s[:a]+'    extern void stress_run(void);\n    stress_run();\n'+s[b+m.start():]
# HSI/2 × 16 gives the polled fixture enough CPU time to receive back-to-back bytes.
s=s.replace('RCC_PLL_NONE;', 'RCC_PLL_ON;\n    RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSI_DIV2;\n    RCC_OscInitStruct.PLL.PLLMUL = RCC_PLL_MUL16;')
s=s.replace('RCC_SYSCLKSOURCE_HSI;', 'RCC_SYSCLKSOURCE_PLLCLK;')
s=s.replace('APB1CLKDivider = RCC_HCLK_DIV1;', 'APB1CLKDivider = RCC_HCLK_DIV2;')
s=s.replace('FLASH_LATENCY_0','FLASH_LATENCY_2')
assert 'RCC_PLL_MUL16' in s
main.write_text(s)
(work/'Core/Src/uart_stress.c').write_bytes(Path('tools/perf/p01_uart_stress.c').read_bytes())
p=work/'Makefile'
p.write_text(p.read_text().replace('C_SOURCES =  ', 'C_SOURCES = Core/Src/uart_stress.c '))
with (work/'build.log').open('w') as f:
 r=subprocess.run(['make','-j4'],cwd=work,stdout=f,stderr=subprocess.STDOUT)
print(work)
if r.returncode:
 print((work/'build.log').read_text()[-3000:])
 raise SystemExit(r.returncode)
subprocess.run(['arm-none-eabi-nm','-n',str(work/'build/p01.elf')],stdout=(work/'symbols').open('w'),check=True)
print([line for line in (work/'symbols').read_text().splitlines() if 'stress_stats' in line])
