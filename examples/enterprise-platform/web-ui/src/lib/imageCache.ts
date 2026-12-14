// Shared artifactId → object-URL cache for authenticated images (see LazyAuthImage).
// Deduplicates concurrent requests so re-renders and scrolling never refetch the same image.

import { fetchArtifactBlobUrl, onTokenChange } from "@/api/client";

export type BlobFetcher = (artifactId: string) => Promise<string>;

export interface BlobUrlCache {
  /** Cached URL if already resolved (synchronous, for first paint). */
  peek(artifactId: string): string | undefined;
  /** Resolve (fetching at most once per id; concurrent callers share the request). */
  get(artifactId: string): Promise<string>;
  /** Revoke every URL and forget everything (identity switch). */
  clear(): void;
  readonly size: number;
}

export function createBlobUrlCache(
  fetcher: BlobFetcher,
  revoke: (url: string) => void = (u) => URL.revokeObjectURL(u),
  maxEntries = 100,
): BlobUrlCache {
  const cap = Math.max(1, maxEntries);
  const urls = new Map<string, string>();
  const inflight = new Map<string, Promise<string>>();
  let generation = 0;

  const touch = (id: string, url: string): string => {
    urls.delete(id);
    urls.set(id, url);
    return url;
  };

  return {
    peek: (id) => {
      const hit = urls.get(id);
      return hit === undefined ? undefined : touch(id, hit);
    },
    get(id) {
      const hit = urls.get(id);
      if (hit !== undefined) return Promise.resolve(touch(id, hit));
      const pending = inflight.get(id);
      if (pending) return pending;
      const gen = generation;
      const p = fetcher(id).then(
        (url) => {
          // Cleared while in flight (identity switch): never cache under the new identity.
          if (gen !== generation) {
            revoke(url);
            throw new Error("Image cache was cleared");
          }
          inflight.delete(id);
          touch(id, url);
          while (urls.size > cap) {
            const oldest = urls.keys().next().value;
            if (oldest === undefined) break;
            const evicted = urls.get(oldest);
            urls.delete(oldest);
            if (evicted !== undefined) revoke(evicted);
          }
          return url;
        },
        (err: unknown) => {
          // Failures are not cached: a later mount may retry.
          if (gen === generation) inflight.delete(id);
          throw err;
        },
      );
      inflight.set(id, p);
      return p;
    },
    clear() {
      generation++;
      urls.forEach((u) => revoke(u));
      urls.clear();
      inflight.clear();
    },
    get size() {
      return urls.size;
    },
  };
}

/** App-wide cache; dropped on identity switch so one user's images never show for another. */
export const imageCache = createBlobUrlCache((id) => fetchArtifactBlobUrl(id, true));
onTokenChange(() => imageCache.clear());
