/**
 * The API's own sentence when it refused work that no worker would run (R9-469, R9-476), or
 * `null` for any other failure. It says what to change, so it is shown as it is.
 */
export function backgroundWorkRefusal(error: unknown): string | null {
  return error instanceof Error &&
    "code" in error &&
    error.code === "background_work_unavailable"
    ? error.message
    : null;
}
