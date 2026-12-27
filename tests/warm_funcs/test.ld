/* The smallest image with Kvasir's regions, RAM out of a direct branch's reach: the hot and warm functions in .data. */
MEMORY
{
    flash (rx)  : ORIGIN = 0x10000000, LENGTH = 1M
    ram   (rwx) : ORIGIN = 0x20000000, LENGTH = 64K
}
ENTRY(entry)
SECTIONS
{
    .text : { *(.text*) *(.rodata*) } > flash
    .data : { *(.data*) *(.hotfunc*) } > ram AT > flash
    .bss (NOLOAD) : { *(.bss*) *(COMMON) } > ram
    /DISCARD/ : { *(.ARM.exidx*) }
}
_LINKER_INTERN_rom_start_ = ORIGIN(flash);
_LINKER_INTERN_rom_end_   = ORIGIN(flash) + LENGTH(flash);
_LINKER_INTERN_ram_start_ = ORIGIN(ram);
_LINKER_INTERN_ram_end_   = ORIGIN(ram) + LENGTH(ram);
