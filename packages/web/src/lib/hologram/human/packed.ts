/** The packed arrays of head-2.bin and body-2.bin: public/holograms/README.md. */
const LOAD_MS = 30_000;

const ARRAYS = {
  int16: Int16Array,
  uint16: Uint16Array,
  uint8: Uint8Array,
  int8: Int8Array,
};

export interface PackedArray {
  type: keyof typeof ARRAYS;
  /** Bytes from the end of the header. */
  at: number;
  n: number;
}

export function readPacked<Header>(file: ArrayBuffer) {
  const size = new DataView(file).getUint32(0, true);
  const header = JSON.parse(
    new TextDecoder().decode(new Uint8Array(file, 4, size)),
  ) as Header;
  return {
    header,
    get({ type, at, n }: PackedArray) {
      const Kind = ARRAYS[type];
      const start = 4 + size + at;
      return new Kind(file.slice(start, start + n * Kind.BYTES_PER_ELEMENT));
    },
  };
}

/** A file fetched once per visit: every person on a page shares it. So one figure
 * that goes away must not stop the download for the others. After a failure the
 * next one to ask tries again, but not within `rest` ms: until then it fails at
 * once, so a queue of pictures does not wait for the same file again and again. */
export function sharedFile<T>(
  url: string,
  read: (file: ArrayBuffer) => T,
  { timeout = LOAD_MS, rest = 0 } = {},
): () => Promise<T> {
  let loading: Promise<T> | null = null;
  let failedAt: number | null = null;
  return () => {
    if (failedAt !== null && Date.now() - failedAt >= rest) loading = null;
    if (loading) return loading;
    failedAt = null;
    loading = fetch(url, { signal: AbortSignal.timeout(timeout) })
      .then((response) => {
        if (!response.ok) throw new Error(`${url}: ${response.status}`);
        return response.arrayBuffer();
      })
      .then(read)
      .catch((error) => {
        failedAt = Date.now();
        throw error;
      });
    return loading;
  };
}

/** The download goes on for the other figures; this one stops waiting for it. */
export async function untilAborted<T>(work: Promise<T>, signal: AbortSignal) {
  signal.throwIfAborted();
  let stop = () => {};
  const aborted = new Promise<never>((_, reject) => {
    stop = () => reject(signal.reason);
    signal.addEventListener("abort", stop);
  });
  try {
    return await Promise.race([work, aborted]);
  } finally {
    signal.removeEventListener("abort", stop);
  }
}
