#!/usr/bin/env node
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

const TEMPLATE_PATH = path.resolve(
  import.meta.dirname,
  "..",
  "clusters",
  "my-cluster",
  "releases",
  "apps",
  "templates",
  "forgejo",
  "home.tmpl",
);

function loadShowcaseModule() {
  const html = fs.readFileSync(TEMPLATE_PATH, "utf8");
  const match = html.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(match, "home.tmpl must contain a <script> block");

  delete globalThis.__rgShowcase;
  new Function(match[1])();
  const exported = globalThis.__rgShowcase;
  delete globalThis.__rgShowcase;
  assert.ok(exported, "home.tmpl must export __rgShowcase when document is undefined");
  return exported;
}

const showcase = loadShowcaseModule();

test("parseTagsFromSearch normalizes, splits commas, and deduplicates", () => {
  assert.deepEqual(showcase.parseTagsFromSearch(""), []);
  assert.deepEqual(showcase.parseTagsFromSearch("?tag=Go,nix&tag=go&tag=%20CV-Backend%20"), [
    "go",
    "nix",
    "cv-backend",
  ]);
  assert.deepEqual(showcase.parseTagsFromSearch("?foo=bar&tag=,,rust,"), ["rust"]);
});

test("filterVisibleRepos excludes private, internal, fork, archived, and hide-tagged repos", () => {
  const repos = [
    { name: "ok", topics: ["Nix", "ai-refresh", "cv-devops", "nix"] },
    { name: "priv", private: true, topics: ["nix"] },
    { name: "int", internal: true, topics: ["nix"] },
    { name: "frk", fork: true, topics: ["nix"] },
    { name: "arch", archived: true, topics: ["nix"] },
    { name: "hidden", topics: ["nix", "HIDE"] },
  ];

  const visible = showcase.filterVisibleRepos(repos);
  assert.equal(visible.length, 1);
  assert.equal(visible[0].name, "ok");
  assert.deepEqual(visible[0].topics, ["nix"]);
  assert.deepEqual(visible[0].filterTopics, ["nix", "cv-devops"]);
});

test("matchesSelectedTags matches both visible tags and hidden cv- resume tags", () => {
  const [repo] = showcase.filterVisibleRepos([
    { name: "proj", topics: ["k8s", "cv-sre", "ai-refresh"] },
  ]);

  assert.equal(showcase.matchesSelectedTags(repo, []), true);
  assert.equal(showcase.matchesSelectedTags(repo, ["k8s"]), true);
  assert.equal(showcase.matchesSelectedTags(repo, ["cv-sre"]), true);
  assert.equal(showcase.matchesSelectedTags(repo, ["k8s", "cv-sre"]), true);
  assert.equal(showcase.matchesSelectedTags(repo, ["k8s", "missing"]), false);
});

test("collectTags counts only visible topics, excludes cv- tags, and sorts by frequency then name", () => {
  const visible = showcase.filterVisibleRepos([
    { name: "a", topics: ["zeta", "alpha", "cv-hidden"] },
    { name: "b", topics: ["alpha", "beta", "cv-hidden"] },
    { name: "c", topics: ["beta"] },
  ]);

  assert.deepEqual(showcase.collectTags(visible), ["alpha", "beta", "zeta"]);
});

test("isSafeUrl allows http(s) and root-relative paths but rejects protocol-relative and javascript URLs", () => {
  assert.equal(showcase.isSafeUrl("https://git.xinfra.ru/nikmosi/flux"), true);
  assert.equal(showcase.isSafeUrl("http://localhost:3000"), true);
  assert.equal(showcase.isSafeUrl("/nikmosi/flux"), true);
  assert.equal(showcase.isSafeUrl("//evil.example/x"), false);
  assert.equal(showcase.isSafeUrl("javascript:alert(1)"), false);
  assert.equal(showcase.isSafeUrl(null), false);
});

test("formatYearMonth extracts YYYY-MM prefix safely", () => {
  assert.equal(showcase.formatYearMonth("2026-12-30T23:00:00Z"), "2026-12");
  assert.equal(showcase.formatYearMonth("invalid"), "");
  assert.equal(showcase.formatYearMonth(undefined), "");
});

function makeMockResponse({ ok = true, status = 200, data = [], totalCount = null } = {}) {
  const headerMap = new Map();
  if (totalCount !== null) {
    headerMap.set("x-total-count", String(totalCount));
  }
  return {
    ok,
    status,
    headers: {
      get(name) {
        const value = headerMap.get(String(name).toLowerCase());
        return value === undefined ? null : value;
      },
    },
    async json() {
      return { data };
    },
  };
}

test("fetchAllRepos fetches multiple pages and stops once X-Total-Count is reached", async () => {
  const page1 = Array.from({ length: 50 }, (_, i) => ({
    id: i + 1,
    name: `repo-${i + 1}`,
    full_name: `nikmosi/repo-${i + 1}`,
  }));
  const page2 = [
    { id: 51, name: "repo-51", full_name: "nikmosi/repo-51" },
    { id: 52, name: "repo-52", full_name: "nikmosi/repo-52" },
  ];
  const pages = [
    makeMockResponse({ data: page1, totalCount: 52 }),
    makeMockResponse({ data: page2, totalCount: 52 }),
  ];
  const calls = [];
  const mockFetch = async (url, options) => {
    calls.push({ url, options });
    const next = pages.shift();
    assert.ok(next, `unexpected extra request: ${url}`);
    return next;
  };

  const result = await showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch);

  assert.equal(calls.length, 2);
  assert.equal(
    calls[0].url,
    "https://git.xinfra.ru/api/v1/repos/search?limit=50&page=1&sort=updated&order=desc",
  );
  assert.equal(calls[0].options.credentials, "omit");
  assert.equal(
    calls[1].url,
    "https://git.xinfra.ru/api/v1/repos/search?limit=50&page=2&sort=updated&order=desc",
  );
  assert.equal(calls[1].options.credentials, "omit");
  assert.equal(result.length, 52);
  assert.equal(result[0].id, 1);
  assert.equal(result[51].id, 52);
});

test("fetchAllRepos stops on an empty page when X-Total-Count is absent", async () => {
  const pages = [
    makeMockResponse({ data: [{ id: 1, name: "a", full_name: "nikmosi/a" }] }),
    makeMockResponse({ data: [{ id: 2, name: "b", full_name: "nikmosi/b" }] }),
    makeMockResponse({ data: [] }),
  ];
  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    return pages.shift();
  };

  const result = await showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch);

  assert.equal(calls.length, 3);
  assert.deepEqual(
    result.map((r) => r.id),
    [1, 2],
  );
});

test("fetchAllRepos returns empty array in one request when first page is empty", async () => {
  let calls = 0;
  const mockFetch = async () => {
    calls += 1;
    return makeMockResponse({ data: [] });
  };

  const result = await showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch);

  assert.equal(calls, 1);
  assert.deepEqual(result, []);
});

test("fetchAllRepos deduplicates across pages by id and full_name fallback without collapsing same bare name", async () => {
  const pages = [
    makeMockResponse({
      data: [
        { id: 10, name: "shared", full_name: "alice/shared" },
        { name: "fallback", full_name: "NikMosi/Fallback" },
      ],
      totalCount: 6,
    }),
    makeMockResponse({
      data: [
        { id: 10, name: "shared", full_name: "alice/shared" },
        { id: 11, name: "shared", full_name: "bob/shared" },
        { name: "fallback", full_name: "nikmosi/fallback" },
        { name: "other", full_name: "nikmosi/other" },
      ],
      totalCount: 6,
    }),
  ];
  const mockFetch = async () => pages.shift();

  const result = await showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch);

  assert.deepEqual(
    result.map((r) => r.full_name),
    ["alice/shared", "NikMosi/Fallback", "bob/shared", "nikmosi/other"],
  );
});

test("fetchAllRepos rejects on non-ok HTTP response on a later page", async () => {
  const pages = [
    makeMockResponse({
      data: [{ id: 1, name: "a", full_name: "nikmosi/a" }],
      totalCount: 2,
    }),
    makeMockResponse({ ok: false, status: 503, data: [] }),
  ];
  const mockFetch = async () => pages.shift();

  await assert.rejects(
    () => showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch),
    /HTTP 503/,
  );
});

test("fetchAllRepos propagates network rejections from fetch", async () => {
  const mockFetch = async () => {
    throw new Error("network down");
  };

  await assert.rejects(
    () => showcase.fetchAllRepos("https://git.xinfra.ru", mockFetch),
    /network down/,
  );
});
