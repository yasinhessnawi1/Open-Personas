/**
 * What a page knows from a sharing route: its answer, `undefined` where there is nothing to show
 * (a 404: no sharing here, or never used while it is switched off), and `null` when the answer
 * did not come. Only the second hides the section, so a failure is never read as "not shared".
 */
export async function sharingAnswer<T>(
  request: Promise<{ data?: T; response: Response }>,
): Promise<T | null | undefined> {
  const { data, response } = await request;
  if (response.status === 404) return undefined;
  return data ?? null;
}
