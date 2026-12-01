export async function markUploadComplete(
  state: string, confirmedLines: number, expectedLines: number,
  update: () => Promise<unknown>,
): Promise<void> {
  if (!['UPLOADING', 'COMPLETE'].includes(state)
    || !Number.isInteger(expectedLines) || expectedLines < 1
    || confirmedLines !== expectedLines) {
    throw new Error('Upload completion requires every expected line to be confirmed.');
  }
  if (state !== 'COMPLETE') await update();
}
