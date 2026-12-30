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
