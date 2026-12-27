/** @file
  TB375FC override of UniXNURamDiskDxe: locate and publish the embedded
  "TB375FCESP " FAT12/FAT16 payload volume inside the LK boot ramdisk.

  Why this exists
  ---------------
  SiliciumPkg's ModuleEntryPoint.S overwrites x0 before creating any entry
  argument HOB, and pack_vendor_fat.py embeds the outer FAT16 ESP volume
  after vendor_boot's compressed PLATFORM fragment rather than at byte 0 of
  linux,initrd-start. This driver uses a 3-tier fallback:
    1. Entry argument HOB (0xDAEE82E6-...) FDT /chosen initrd range.
    2. LK live DTB at 0x47C80000 /chosen initrd range.
    3. Direct scan of the 64 MiB "Boot Ramdisk" window (0x66F00000..0x6AEFFFFF).

  SPDX-License-Identifier: BSD-2-Clause
**/

#include <Uefi.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/FdtLib.h>
#include <Library/HobLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Protocol/BlockIo.h>
#include <Protocol/DevicePath.h>

#define RAM_BLOCK_SIZE       512U
#define TB375FC_LK_DTB_ADDR  0x47C80000ULL
#define TB375FC_INITRD_BASE  0x66F00000ULL
#define TB375FC_INITRD_SIZE  0x04000000U
#define TB375FC_MAX_SCAN     (128U * 1024U * 1024U)

// Mu-Silicium SEC stores the incoming x0 value in this HOB as a UINT64 (when present).
STATIC CONST EFI_GUID  mEntryArgHobGuid = {
  0xDAEE82E6, 0x8090, 0x4E72, { 0xBF, 0xB9, 0x78, 0xC1, 0x3C, 0xD4, 0xE3, 0x59 }
};

#pragma pack(1)
typedef struct {
  VENDOR_DEVICE_PATH          Vendor;
  EFI_DEVICE_PATH_PROTOCOL    End;
} RAM_BLOCK_DEVICE_PATH;
#pragma pack()

STATIC RAM_BLOCK_DEVICE_PATH  mDevicePath = {
  {
    {
      HARDWARE_DEVICE_PATH,
      HW_VENDOR_DP,
      { (UINT8)sizeof (VENDOR_DEVICE_PATH), (UINT8)(sizeof (VENDOR_DEVICE_PATH) >> 8) }
    },
    { 0xA9C6827C, 0x1BD8, 0x410C, { 0x88, 0x5A, 0xC4, 0x65, 0x00, 0xF7, 0xD8, 0x36 } }
  },
  {
    END_DEVICE_PATH_TYPE,
    END_ENTIRE_DEVICE_PATH_SUBTYPE,
    { sizeof (EFI_DEVICE_PATH_PROTOCOL), 0 }
  }
};

STATIC UINT8                 *mRamBase;
STATIC EFI_BLOCK_IO_MEDIA    mMedia;

STATIC
UINT64
ReadCells (
  IN CONST VOID  *Data,
  IN UINT32      Cells
  )
{
  if (Cells == 2) {
    return Fdt64ToCpu (ReadUnaligned64 (Data));
  }

  return Fdt32ToCpu (ReadUnaligned32 (Data));
}

STATIC
EFI_STATUS
EFIAPI
RamBlockReset (
  IN EFI_BLOCK_IO_PROTOCOL  *This,
  IN BOOLEAN                ExtendedVerification
  )
{
  (VOID)This;
  (VOID)ExtendedVerification;
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
RamBlockRead (
  IN  EFI_BLOCK_IO_PROTOCOL  *This,
  IN  UINT32                 MediaId,
  IN  EFI_LBA                Lba,
  IN  UINTN                  BufferSize,
  OUT VOID                   *Buffer
  )
{
  (VOID)This;
  if (Buffer == NULL) {
    return EFI_INVALID_PARAMETER;
  }

  if (MediaId != mMedia.MediaId) {
    return EFI_MEDIA_CHANGED;
  }

  if ((BufferSize % RAM_BLOCK_SIZE) != 0) {
    return EFI_BAD_BUFFER_SIZE;
  }

  if ((Lba > mMedia.LastBlock) || ((BufferSize / RAM_BLOCK_SIZE) > (mMedia.LastBlock + 1 - Lba))) {
    return EFI_INVALID_PARAMETER;
  }

  CopyMem (Buffer, mRamBase + (UINTN)(Lba * RAM_BLOCK_SIZE), BufferSize);
  return EFI_SUCCESS;
}

STATIC
EFI_STATUS
EFIAPI
RamBlockWrite (
  IN EFI_BLOCK_IO_PROTOCOL  *This,
  IN UINT32                 MediaId,
  IN EFI_LBA                Lba,
  IN UINTN                  BufferSize,
  IN VOID                   *Buffer
  )
{
  (VOID)This;
  (VOID)MediaId;
  (VOID)Lba;
  (VOID)BufferSize;
  (VOID)Buffer;
  return EFI_WRITE_PROTECTED;
}

STATIC
EFI_STATUS
EFIAPI
RamBlockFlush (
  IN EFI_BLOCK_IO_PROTOCOL  *This
  )
{
  (VOID)This;
  return EFI_SUCCESS;
}

STATIC EFI_BLOCK_IO_PROTOCOL  mBlockIo = {
  EFI_BLOCK_IO_PROTOCOL_REVISION,
  &mMedia,
  RamBlockReset,
  RamBlockRead,
  RamBlockWrite,
  RamBlockFlush
};

STATIC
BOOLEAN
IsPayloadFatBootSector (
  IN  CONST UINT8  *P,
  IN  UINTN        Remaining,
  OUT UINTN        *SizeOut
  )
{
  UINT16  BytesPerSector;
  UINT8   SectorsPerCluster;
  UINT16  ReservedSectors;
  UINT8   NumFats;
  UINT16  RootEntries;
  UINT16  FatSectors;
  UINT32  TotalSectors;
  UINTN   MetadataSectors;

  if ((P == NULL) || (SizeOut == NULL) || (Remaining < RAM_BLOCK_SIZE)) {
    return FALSE;
  }

  if ((P[510] != 0x55) || (P[511] != 0xAA)) {
    return FALSE;
  }

  BytesPerSector = ReadUnaligned16 ((CONST UINT16 *)(P + 11));
  if (BytesPerSector != RAM_BLOCK_SIZE) {
    return FALSE;
  }

  if (CompareMem (P + 43, "TB375FCESP ", 11) != 0) {
    return FALSE;
  }

  if ((CompareMem (P + 54, "FAT12   ", 8) != 0) &&
      (CompareMem (P + 54, "FAT16   ", 8) != 0))
  {
    return FALSE;
  }

  SectorsPerCluster = P[13];
  if ((SectorsPerCluster == 0) || (SectorsPerCluster > 128) ||
      ((SectorsPerCluster & (SectorsPerCluster - 1)) != 0))
  {
    return FALSE;
  }

  NumFats = P[16];
  if ((NumFats == 0) || (NumFats > 2)) {
    return FALSE;
  }

  ReservedSectors = ReadUnaligned16 ((CONST UINT16 *)(P + 14));
  RootEntries     = ReadUnaligned16 ((CONST UINT16 *)(P + 17));
  FatSectors      = ReadUnaligned16 ((CONST UINT16 *)(P + 22));
  if ((ReservedSectors == 0) || (RootEntries == 0) || (FatSectors == 0)) {
    return FALSE;
  }

  TotalSectors = ReadUnaligned16 ((CONST UINT16 *)(P + 19));
  if (TotalSectors == 0) {
    TotalSectors = ReadUnaligned32 ((CONST UINT32 *)(P + 32));
  }

  if ((TotalSectors == 0) || ((UINTN)TotalSectors > (Remaining / RAM_BLOCK_SIZE))) {
    return FALSE;
  }

  MetadataSectors = (UINTN)ReservedSectors +
                    (UINTN)NumFats * (UINTN)FatSectors +
                    (((UINTN)RootEntries * 32U + (RAM_BLOCK_SIZE - 1U)) / RAM_BLOCK_SIZE);
  if (MetadataSectors >= (UINTN)TotalSectors) {
    return FALSE;
  }

  *SizeOut = (UINTN)TotalSectors * RAM_BLOCK_SIZE;
  return TRUE;
}

STATIC
UINT8 *
FindPayloadFat (
  IN  UINT8  *Base,
  IN  UINTN  Length,
  OUT UINTN  *SizeOut
  )
{
  UINTN  Offset;
  UINTN  Limit;

  if ((Base == NULL) || (SizeOut == NULL) || (Length < RAM_BLOCK_SIZE) || (Length > TB375FC_MAX_SCAN)) {
    return NULL;
  }

  Limit = Length - RAM_BLOCK_SIZE;

  // Pass 1: fast 4-byte aligned scan (pack_vendor_fat.py aligns FAT start to 4 bytes).
  for (Offset = 0; Offset <= Limit; Offset += 4) {
    UINT8  *P = Base + Offset;
    if ((P[43] != 'T') || (P[44] != 'B') || (P[45] != '3')) {
      continue;
    }

    if (IsPayloadFatBootSector (P, Length - Offset, SizeOut)) {
      return P;
    }
  }

  // Pass 2: byte-aligned fallback (handles odd-sized init_boot concatenation before vendor_boot).
  for (Offset = 0; Offset <= Limit; Offset++) {
    UINT8  *P;
    if ((Offset & 3U) == 0) {
      continue;
    }

    P = Base + Offset;
    if ((P[43] != 'T') || (P[44] != 'B') || (P[45] != '3')) {
      continue;
    }

    if (IsPayloadFatBootSector (P, Length - Offset, SizeOut)) {
      return P;
    }
  }

  return NULL;
}

STATIC
EFI_STATUS
PublishFatRange (
  IN UINT64  Start,
  IN UINT64  Size
  )
{
  EFI_HANDLE  Handle;
  EFI_STATUS  Status;

  if ((Size < RAM_BLOCK_SIZE) || ((Size % RAM_BLOCK_SIZE) != 0)) {
    return EFI_INVALID_PARAMETER;
  }

  mRamBase                = (UINT8 *)(UINTN)Start;
  mMedia.MediaId          = 1;
  mMedia.RemovableMedia   = FALSE;
  mMedia.MediaPresent     = TRUE;
  mMedia.LogicalPartition = FALSE;
  mMedia.ReadOnly         = TRUE;
  mMedia.WriteCaching     = FALSE;
  mMedia.BlockSize        = RAM_BLOCK_SIZE;
  mMedia.IoAlign          = 1;
  mMedia.LastBlock        = (Size / RAM_BLOCK_SIZE) - 1;

  Handle = NULL;
  Status = gBS->InstallMultipleProtocolInterfaces (
                  &Handle,
                  &gEfiDevicePathProtocolGuid,
                  &mDevicePath,
                  &gEfiBlockIoProtocolGuid,
                  &mBlockIo,
                  NULL
                  );
  DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: TB375FCESP FAT at 0x%lx size 0x%lx %r\n", Start, Size, Status));
  return Status;
}

STATIC
BOOLEAN
TryPublishFromFdt (
  IN CONST VOID  *Fdt,
  IN CONST CHAR8 *Source
  )
{
  INT32       Chosen;
  CONST VOID  *StartProp;
  CONST VOID  *EndProp;
  INT32       StartLength;
  INT32       EndLength;
  UINT64      Start;
  UINT64      End;
  UINTN       Length;
  UINTN       FatSize;
  UINT8       *Fat;

  if ((Fdt == NULL) || (((UINTN)Fdt & 3U) != 0) || (FdtCheckHeader (Fdt) != 0)) {
    return FALSE;
  }

  Chosen = FdtPathOffset (Fdt, "/chosen");
  if (Chosen < 0) {
    DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: %a FDT has no /chosen\n", Source));
    return FALSE;
  }

  StartProp = FdtGetProp (Fdt, Chosen, "linux,initrd-start", &StartLength);
  EndProp   = FdtGetProp (Fdt, Chosen, "linux,initrd-end", &EndLength);
  if ((StartProp == NULL) || (EndProp == NULL) ||
      ((StartLength != 4) && (StartLength != 8)) ||
      ((EndLength != 4) && (EndLength != 8)))
  {
    DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: %a FDT has no initrd props\n", Source));
    return FALSE;
  }

  Start = ReadCells (StartProp, (UINT32)(StartLength / 4));
  End   = ReadCells (EndProp, (UINT32)(EndLength / 4));
  if ((End <= Start) || ((End - Start) > TB375FC_MAX_SCAN)) {
    DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: %a FDT invalid initrd 0x%lx-0x%lx\n", Source, Start, End));
    return FALSE;
  }

  Length = (UINTN)(End - Start);
  if ((Length % RAM_BLOCK_SIZE) != 0) {
    Length = ((Length + RAM_BLOCK_SIZE - 1U) / RAM_BLOCK_SIZE) * RAM_BLOCK_SIZE;
  }

  FatSize = 0;
  Fat     = FindPayloadFat ((UINT8 *)(UINTN)Start, Length, &FatSize);
  if (Fat == NULL) {
    DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: %a initrd 0x%lx (%lu B) has no TB375FCESP FAT\n", Source, Start, (UINT64)Length));
    return FALSE;
  }

  return !EFI_ERROR (PublishFatRange ((UINT64)(UINTN)Fat, (UINT64)FatSize));
}

EFI_STATUS
EFIAPI
UniXNURamDiskDxeEntry (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_HOB_GUID_TYPE  *Hob;
  UINT64             Dtb;
  UINTN              FatSize;
  UINT8              *Fat;

  (VOID)ImageHandle;
  (VOID)SystemTable;

  // Tier 1: Entry argument HOB passed from SEC (if available).
  Hob = GetFirstGuidHob (&mEntryArgHobGuid);
  if ((Hob != NULL) && (GET_GUID_HOB_DATA_SIZE (Hob) >= sizeof (UINT64))) {
    Dtb = ReadUnaligned64 ((CONST UINT64 *)GET_GUID_HOB_DATA (Hob));
    if (TryPublishFromFdt ((CONST VOID *)(UINTN)Dtb, "HOB")) {
      return EFI_SUCCESS;
    }
  }

  // Tier 2: LK live DTB at fixed tags_addr (0x47C80000).
  if (TryPublishFromFdt ((CONST VOID *)(UINTN)TB375FC_LK_DTB_ADDR, "LK-DTB")) {
    return EFI_SUCCESS;
  }

  // Tier 3: Direct scan of the 64 MiB "Boot Ramdisk" reservation (0x66F00000..0x6AEFFFFF).
  FatSize = 0;
  Fat     = FindPayloadFat ((UINT8 *)(UINTN)TB375FC_INITRD_BASE, TB375FC_INITRD_SIZE, &FatSize);
  if (Fat != NULL) {
    (VOID)PublishFatRange ((UINT64)(UINTN)Fat, (UINT64)FatSize);
    return EFI_SUCCESS;
  }

  DEBUG ((DEBUG_ERROR, "UNIXNURAMDISK: TB375FCESP FAT volume not found in HOB, LK-DTB, or 0x%lx\n", TB375FC_INITRD_BASE));
  return EFI_SUCCESS;
}
