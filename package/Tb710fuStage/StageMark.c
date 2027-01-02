// SPDX-License-Identifier: BSD-2-Clause-Patent
/*
 * TB710FU early-boot screen stages (diagnostic only).
 *
 * Paints the current XNU startup checkpoint as text on the GOP framebuffer the
 * boot loader handed over in boot_args.Video.  The panel keeps the last mark
 * visible when the kernel stops, so a photo shows how far boot got even when
 * the CDC endpoint never enumerates.
 *
 * Every mark installs a private one-entry TTBR0 mapping for the framebuffer,
 * draws through it and restores TTBR0/TCR_EL1 before returning.  The kernel
 * keeps executing from TTBR1; no kernel page table, MAIR, cache or exception
 * setting is left changed.  PSTATE.PAN is cleared only inside the short
 * drawing window (interrupts masked) because arm_init enables it before
 * arm_vm_init.
 */
#include "StageFont.h"

typedef unsigned long long stage_u64;
typedef unsigned int stage_u32;

#define STAGE_TEXT_ROWS 48u

void tb710fu_stage_capture(const void *boot_args);
void tb710fu_stage_mark(int stage, const char *text);

static stage_u64 gStageFbPa;
static stage_u64 gStageRowBytes;
static stage_u64 gStageVirtBase;
static stage_u64 gStagePhysBase;
static stage_u32 gStageWidth;
static stage_u32 gStageHeight;
static int gStageReady;
static stage_u64 gStageTables[1024] __attribute__((aligned(4096)));

static const stage_u32 gStageColors[8] = {
	0xffff0000u, 0xff00ff00u, 0xff0000ffu, 0xffffff00u,
	0xff00ffffu, 0xffff00ffu, 0xffff8000u, 0xffffffffu,
};

static stage_u64 stageReadTcr(void)
{
	stage_u64 value;

	__asm__ volatile("mrs %0, tcr_el1" : "=r"(value));
	return value;
}

static stage_u64 stageReadTtbr0(void)
{
	stage_u64 value;

	__asm__ volatile("mrs %0, ttbr0_el1" : "=r"(value));
	return value;
}

static void stageWriteTtbr0Tcr(stage_u64 ttbr0, stage_u64 tcr)
{
	__asm__ volatile("dsb sy\nmsr ttbr0_el1, %0\nmsr tcr_el1, %1\nisb\ntlbi vmalle1\ndsb sy\nisb"
	    :: "r"(ttbr0), "r"(tcr) : "memory");
}

static stage_u64 stagePanGet(void)
{
	return (stage_u64)__builtin_arm_rsr("pan");
}

static void stagePanSet(stage_u64 value)
{
	/* __builtin_arm_wsr requires a constant integer; PAN is a single bit. */
	if (value != 0) {
		__builtin_arm_wsr("pan", 1);
	} else {
		__builtin_arm_wsr("pan", 0);
	}
}

static stage_u64 stageIrqSave(void)
{
	stage_u64 value;

	__asm__ volatile("mrs %0, daif" : "=r"(value));
	__asm__ volatile("msr daifset, #2" ::: "memory");
	return value;
}

static void stageIrqRestore(stage_u64 value)
{
	__asm__ volatile("msr daif, %0" :: "r"(value) : "memory");
}

static void stageClean(const void *start, stage_u64 bytes)
{
	stage_u64 line;
	stage_u64 at;
	stage_u64 end;

	__asm__ volatile("mrs %0, ctr_el0" : "=r"(line));
	line = 4ull << ((line >> 16) & 15u);
	if (line == 0) {
		return;
	}
	at = (stage_u64)(unsigned long)start;
	end = at + bytes;
	while (at < end) {
		__asm__ volatile("dc cvac, %0" :: "r"(at) : "memory");
		at += line;
	}
	__asm__ volatile("dsb sy" ::: "memory");
}

/* boot_args is copied verbatim from DarwinBoot: Video sits at byte 0x28. */
void tb710fu_stage_capture(const void *boot_args)
{
	const volatile stage_u64 *words = (const volatile stage_u64 *)boot_args;
	stage_u64 fb;
	stage_u64 row;
	stage_u64 width;
	stage_u64 height;

	if (boot_args == (const void *)0) {
		return;
	}
	fb = words[5];
	row = words[7];
	width = words[8];
	height = words[9];
	if (fb == 0 || row == 0 || width < 320u || width > 8192u || height < 320u || height > 8192u ||
	    row < width * 4u || row > 65536u) {
		return;
	}
	gStageVirtBase = words[1];
	gStagePhysBase = words[2];
	gStageFbPa = fb;
	gStageRowBytes = row;
	gStageWidth = (stage_u32)width;
	gStageHeight = (stage_u32)height;
	gStageReady = 1;
}

static void stageDrawText(volatile stage_u32 *base, stage_u32 x, stage_u32 y, stage_u32 scale,
    const char *text)
{
	stage_u32 origin = x;

	while (*text != '\0') {
		stage_u32 c = (stage_u32)(unsigned char)*text++;

		if (c == '\n') {
			x = origin;
			y += 21u * scale;
			continue;
		}
		if (c < 32u || c > 126u) {
			c = '?';
		}
		if (x + 8u * scale >= gStageWidth) {
			x = origin;
			y += 21u * scale;
		}
		for (stage_u32 r = 0; r < 19u; r++) {
			unsigned int bits = gStageFont[c - 32u][r];

			for (stage_u32 col = 0; col < 8u; col++) {
				stage_u32 color = (bits & (128u >> col)) ? 0xffeeeeeeu : 0xff000000u;

				for (stage_u32 yy = 0; yy < scale; yy++) {
					stage_u32 py = y + r * scale + yy;
					volatile stage_u32 *row;

					if (py >= gStageHeight) {
						continue;
					}
					row = base + (stage_u64)py * (gStageRowBytes >> 2);
					for (stage_u32 xx = 0; xx < scale; xx++) {
						stage_u32 px = x + col * scale + xx;

						if (px < gStageWidth) {
							row[px] = color;
						}
					}
				}
			}
		}
		x += 8u * scale;
	}
}

void tb710fu_stage_mark(int stage, const char *text)
{
	stage_u64 table_va;
	stage_u64 table_pa;
	stage_u64 old_tcr;
	stage_u64 old_ttbr;
	stage_u64 temp_tcr;
	stage_u64 bytes;
	stage_u64 pa;
	stage_u64 saved_daif;
	stage_u64 saved_pan;
	volatile stage_u32 *base;
	stage_u32 rows;
	stage_u32 scale;
	stage_u32 color;
	stage_u32 index;

	if (gStageReady == 0 || text == (const char *)0) {
		return;
	}
	rows = STAGE_TEXT_ROWS;
	if (rows > gStageHeight) {
		return;
	}
	bytes = gStageRowBytes * (stage_u64)rows;
	if (gStageFbPa > ~0ull - bytes) {
		return;
	}
	table_va = (stage_u64)(unsigned long)gStageTables;
	table_pa = gStagePhysBase + (table_va - gStageVirtBase);

	for (stage_u32 i = 0; i < 1024u; i++) {
		gStageTables[i] = 0;
	}
	gStageTables[(gStageFbPa >> 30) & 511u] = (table_pa + 4096ull) | 3ull;
	pa = gStageFbPa & ~0x1fffffull;
	while (pa < gStageFbPa + bytes) {
		gStageTables[512u + ((pa >> 21) & 511u)] = pa | 0x6000000000070dull;
		pa += 0x200000ull;
	}
	stageClean((const void *)gStageTables, (stage_u64)sizeof(gStageTables));

	saved_daif = stageIrqSave();
	saved_pan = stagePanGet();
	stagePanSet(0);
	old_tcr = stageReadTcr();
	old_ttbr = stageReadTtbr0();
	temp_tcr = (old_tcr & ~0xffffull) | 0x3519ull;
	stageWriteTtbr0Tcr(table_pa, temp_tcr);

	base = (volatile stage_u32 *)(unsigned long)gStageFbPa;
	scale = gStageWidth >= 1600u ? 2u : 1u;
	for (stage_u32 y = 0; y < rows; y++) {
		volatile stage_u32 *row = base + (stage_u64)y * (gStageRowBytes >> 2);

		for (stage_u32 x = 0; x < gStageWidth; x++) {
			row[x] = 0xff000000u;
		}
	}
	index = (stage > 0) ? ((stage_u32)(stage - 1) & 7u) : 0u;
	color = gStageColors[index];
	if (gStageWidth >= 96u) {
		for (stage_u32 y = 0; y < rows; y++) {
			volatile stage_u32 *row = base + (stage_u64)y * (gStageRowBytes >> 2);

			for (stage_u32 x = gStageWidth - 64u; x < gStageWidth; x++) {
				row[x] = color;
			}
		}
	}
	stageDrawText(base, 16u, 4u, scale, text);

	stageWriteTtbr0Tcr(old_ttbr, old_tcr);
	stagePanSet(saved_pan);
	stageIrqRestore(saved_daif);
}
