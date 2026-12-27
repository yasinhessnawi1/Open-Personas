const HASH = /^[0-9a-f]{32}$/;

/**
 * Whether `ref` names a file whose bytes can never change, because its name is a hash of
 * them: `uploads/<32 hex><ext>`, or a file version's `files/<32 hex>/<name>`. Any other
 * ref can get new bytes: an edited attached document keeps
 * `conversations/<c>/documents/<doc>.<ext>`. The same rule as the api's
 * `is_content_addressed_ref` (routes/uploads.py), which decides what it lets a browser keep.
 */
export function isContentAddressedRef(ref: string): boolean {
  const parts = ref.split("/");
  if (parts.length === 3 && parts[0] === "files") return HASH.test(parts[1]);
  const name = parts[parts.length - 1];
  return HASH.test(name.replace(/\.[^.]*$/, ""));
}

/**
 * The `cache` option for a fetch of `ref`. The api sends no validator (ETag or
 * Last-Modified) with a file that can change, so the browser has no way to check a copy it
 * kept: such a file is read past its cache.
 */
export function workspaceFetchCache(ref: string): RequestCache {
  return isContentAddressedRef(ref) ? "default" : "no-store";
}
