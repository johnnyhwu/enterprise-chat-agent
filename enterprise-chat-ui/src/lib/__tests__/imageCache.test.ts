import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fetchArtifactBlobUrl, setToken } from "@/api/client";
import { createBlobUrlCache, imageCache } from "@/lib/imageCache";
import { LazyAuthImage } from "@/components/chat/LazyAuthImage";

const deferred = <T,>() => {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

describe("createBlobUrlCache", () => {
  it("fetches once per artifact and serves later calls from cache", async () => {
    const fetcher = vi.fn(async (id: string) => `blob:${id}`);
    const cache = createBlobUrlCache(fetcher, () => {});
    expect(cache.peek("a1")).toBeUndefined();
    expect(await cache.get("a1")).toBe("blob:a1");
    expect(await cache.get("a1")).toBe("blob:a1");
    expect(cache.peek("a1")).toBe("blob:a1");
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(cache.size).toBe(1);
  });

  it("deduplicates concurrent requests for the same id", async () => {
    const d = deferred<string>();
    const fetcher = vi.fn(() => d.promise);
    const cache = createBlobUrlCache(fetcher, () => {});
    const [p1, p2, p3] = [cache.get("a1"), cache.get("a1"), cache.get("a1")];
    d.resolve("blob:x");
    expect(await Promise.all([p1, p2, p3])).toEqual(["blob:x", "blob:x", "blob:x"]);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("keys by artifact id (thumbnail vs full-res are separate entries)", async () => {
    const fetcher = vi.fn(async (id: string) => `blob:${id}`);
    const cache = createBlobUrlCache(fetcher, () => {});
    await cache.get("a1-disp");
    await cache.get("a1");
    expect(fetcher.mock.calls.map((c) => c[0])).toEqual(["a1-disp", "a1"]);
  });

  it("does not cache failures, so a later call retries", async () => {
    const fetcher = vi.fn().mockRejectedValueOnce(new Error("404")).mockResolvedValueOnce("blob:ok");
    const cache = createBlobUrlCache(fetcher, () => {});
    await expect(cache.get("a1")).rejects.toThrow("404");
    expect(cache.peek("a1")).toBeUndefined();
    expect(await cache.get("a1")).toBe("blob:ok");
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("clear() revokes every URL", async () => {
    const revoke = vi.fn();
    const cache = createBlobUrlCache(async (id) => `blob:${id}`, revoke);
    await cache.get("a1");
    await cache.get("a2");
    cache.clear();
    expect(revoke.mock.calls.map((c) => c[0]).sort()).toEqual(["blob:a1", "blob:a2"]);
    expect(cache.size).toBe(0);
    expect(cache.peek("a1")).toBeUndefined();
  });

  it("a fetch in flight during clear() is revoked, never cached (identity switch)", async () => {
    const d = deferred<string>();
    const revoke = vi.fn();
    const cache = createBlobUrlCache(() => d.promise, revoke);
    const p = cache.get("a1");
    cache.clear();
    d.resolve("blob:old-user");
    await expect(p).rejects.toThrow();
    expect(revoke).toHaveBeenCalledWith("blob:old-user");
    expect(cache.peek("a1")).toBeUndefined();
  });
});

describe("fetchArtifactBlobUrl", () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    setToken("token-alice");
    fetchMock = vi.fn(async () => new Response(new Blob(["png"], { type: "image/png" }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  });
  afterEach(() => {
    imageCache.clear();
    vi.unstubAllGlobals();
  });

  it("GETs the inline download endpoint with the bearer token and returns an object URL", async () => {
    expect(await fetchArtifactBlobUrl("art 1")).toBe("blob:mock");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/api/v1/artifacts/art%201/download?inline=1");
    expect(init.headers).toEqual({ Authorization: "Bearer token-alice" });
  });

  it("omits ?inline=1 when inline=false", async () => {
    await fetchArtifactBlobUrl("a1", false);
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/artifacts/a1/download");
  });

  it("throws ApiError on HTTP errors (renders 'Image unavailable')", async () => {
    fetchMock.mockResolvedValueOnce(new Response("nope", { status: 403 }));
    await expect(fetchArtifactBlobUrl("a1")).rejects.toMatchObject({ name: "ApiError", status: 403 });
  });

  it("shared imageCache: one network request per artifact; cleared on identity switch", async () => {
    await Promise.all([imageCache.get("a1"), imageCache.get("a1")]);
    await imageCache.get("a1");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    setToken("token-bob");
    expect(imageCache.peek("a1")).toBeUndefined();
    await imageCache.get("a1");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toEqual({ Authorization: "Bearer token-bob" });
  });
});

describe("LazyAuthImage first paint", () => {
  it("renders a skeleton (and no fetch) before the image is resolved", () => {
    const fetcher = vi.fn(async () => "blob:x");
    const cache = createBlobUrlCache(fetcher, () => {});
    const html = renderToStaticMarkup(createElement(LazyAuthImage, { artifactId: "a1", filename: "c.png", cache }));
    expect(html).toContain('aria-label="Loading image"');
    expect(html).not.toContain("<img");
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("renders the cached thumbnail (display_artifact_id) synchronously on a cache hit", async () => {
    const cache = createBlobUrlCache(async (id) => `blob:${id}`, () => {});
    await cache.get("a1-disp");
    const html = renderToStaticMarkup(
      createElement(LazyAuthImage, { artifactId: "a1", displayArtifactId: "a1-disp", filename: "c.png", origWidth: 1568, origHeight: 882, cache }),
    );
    expect(html).toContain('src="blob:a1-disp"');
    expect(html).toContain("object-cover");
    expect(html).toContain("1568×882");
  });
});
