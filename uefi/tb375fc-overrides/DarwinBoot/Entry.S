// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <AsmMacroLib.h>

ASM_FUNC(DarwinCurrentEl)
  mrs x0, CurrentEL
  ret

ASM_FUNC(DarwinTranslateEl1)
  at s1e1r, x0
  isb
  mrs x0, par_el1
  ret

// x0=boot_args PA, x1=entry PA, x2=owned PA, x3=flush size, x4=frame buffer
// PA (0 for none), x5=its size in bytes. EL1 only.
ASM_FUNC(DarwinEnter)
  msr daifset, #15
  // Save framebuffer base/size for the post-MMU-off yellow confirmation strip.
  mov x12, x4
  mov x15, x5
  // Paint the top 1/16 of the framebuffer green (BGRA 0xFF00FF00)
  // before cache maintenance, MMU shutdown and the branch to the kernel.
  cbz x4, 2f
  lsr x9, x5, #4
  bic x9, x9, #7
  mov w10, #0xFF00
  movk w10, #0xFF00, lsl #16
  mov x11, x4
3:
  stp w10, w10, [x11], #8
  subs x9, x9, #8
  b.hi 3b
  dsb sy
2:
  add x5, x2, x3
  mrs x6, ctr_el0
  ubfx x6, x6, #16, #4
  mov x7, #4
  lsl x6, x7, x6
  sub x7, x6, #1
  bic x4, x2, x7
  dsb sy
1:
  dc civac, x4
  add x4, x4, x6
  cmp x4, x5
  b.lo 1b
  dsb sy
  // Clean DarwinEnter itself to Point of Coherency (PoC) so instruction
  // fetches immediately after SCTLR_EL1.{M,C,I}=0 see valid instructions
  // in DRAM (EDK2 CoreLoadImage only cleans to PoU via DC CVAU).
  adr x13, ASM_PFX(DarwinEnter)
  adr x14, ASM_PFX(DarwinEnterEnd)
  bic x13, x13, x7
4:
  dc cvac, x13
  add x13, x13, x6
  cmp x13, x14
  b.lo 4b
  dsb sy
  ic iallu
  dsb sy
  isb
  mrs x4, sctlr_el1
  bic x4, x4, #1
  bic x4, x4, #4
  bic x4, x4, #0x1000
  msr sctlr_el1, x4
  isb
  tlbi vmalle1
  dsb sy
  isb
  // Post-MMU-off confirmation: paint a thin 1/64-height yellow strip
  // (BGRA 0xFFFFFF00) right below the green bar (rows 1/16 .. 5/64).
  cbz x12, 5f
  lsr x9, x15, #4
  bic x9, x9, #7
  add x11, x12, x9
  lsr x9, x15, #6
  bic x9, x9, #7
  mov w10, #0xFF00
  movk w10, #0xFFFF, lsl #16
6:
  stp w10, w10, [x11], #8
  subs x9, x9, #8
  b.hi 6b
  dsb sy
5:
  br x1
ASM_FUNC(DarwinEnterEnd)
  nop
