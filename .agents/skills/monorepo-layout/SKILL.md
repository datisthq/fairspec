---
name: monorepo-layout
description: Where things live in the FairSpec monorepo and how root scripts, sections, workflows and release components fit together. Use when adding a section, a root or section script, a CI job, a release component, or a page to the website.
---

# Monorepo layout

One repo, nine sections, one site. The root owns everything shared; a section owns only what
is specific to it.

## Root vs section

| lives at the root                                                           | lives in a section                                |
| --------------------------------------------------------------------------- | ------------------------------------------------- |
| `package.json` scripts, `pnpm-workspace.yaml` + its `catalog:`              | the section's `package.json` and its deps         |
| `.patches/`, the dependency patches `patchedDependencies` lists             |                                                   |
| one `pnpm-lock.yaml`                                                        | `python/uv.lock` (uv owns Python resolution)      |
| `vite.config.ts` fmt + lint for every file                                  | `vite.config.ts` with a `test` or `pack` block    |
| `tsconfig.json` (root files only), `lefthook.yaml`, `.gitleaks.toml`        | `tsconfig.json`, nested `.gitignore`              |
| `.github/`, `.release/`, `.agents/`, `.humans/`, `.scripts/`, `.skills/`    | `README.md`, `CONTRIBUTING.md`, `CHANGELOG.md`    |
| the one `AGENTS.md`                                                         | its `<section>-development` skill (in `.agents/`) |
| the site: `livemark.config.ts`, `.livemark/`, `worker.ts`, `wrangler.jsonc` | the Markdown the site includes                    |

Skills come in two kinds. `.agents/skills/` teaches agents to develop this repo; only it is
symlinked into `.claude/skills` and listed in `AGENTS.md`. `.skills/` holds the `fairspec-*`
skills users install to work with FairSpec. They are a surface (root `AGENTS.md`,
**Terminology**): every command, flag and API name in them must match both CLIs' `--help` and
both libraries, so a change to any interface checks them too.

vite-plus reads `fmt` and `lint` from the root config only; a nested block is silently
ignored, so path-specific lint rules go in the root `overrides` with a section prefix
(`desktop/routes/**`).

The root `vite.config.ts` also has a `test` block, whose `include` is only
`.scripts/-test/*.unit.ts`: repo-wide guards that belong to no section, today the docs guard
and the published-profiles guard.
Root `vp test` runs them; root `test` and `test:unit` call it first, and CI runs it in the always-on
`lint` job, so a docs-only PR is still checked. A section's `vp test` uses its own config and
never picks them up. Root `tsconfig.json` includes `.scripts/` so `pnpm check:types` covers them.

## Scripts

- `pnpm -C <section> <script>` runs one section's script from the root; arguments pass
  through. There are no per-section alias scripts at the root. Use `-C`, not
  `-F ./<section>`: a filter that matches nothing exits 0 having run nothing, while `-C` on a
  wrong directory fails
- Script names follow the `AGENTS.md` rule, `verb[:object]`, as in the other Datist repos —
  never `<target>:<verb>`. Keys stay in alphabetical order
- `pnpm squash` (`.scripts/squash-branch.ts`) lands a worktree branch as one commit on local
  `main`; procedure in **`worktree-workflow`**
- Root `build`, `check:types`, `test:unit` and `test` chain sections **explicitly, in dependency order**
  (`typescript` before `desktop`). Never switch them to `pnpm -r`: that runs every
  `typescript/*` package directly _and_ again through the `typescript` group package's
  fan-out, so each runs twice. Its order is not the problem (desktop's `workspace:*` deps put
  it after `library`); excluding the group needs a negated filter in every chain, the Windows
  quoting trap below
- pnpm runs scripts through `cmd.exe` on Windows, where single quotes are literal: quote
  filters and globs with escaped double quotes (`pnpm -F \"./*\" run build`), never `'./*'`,
  or the filter silently matches nothing and CI fails later with unresolved packages
- A section's `test` never lints — root `test` runs `pnpm check:lint` once for the whole tree
- Python is reached only through `python/package.json`, whose scripts call `uv run …` from
  `python/`. There is no taskipy; pytest, ty, ruff and coverage find their config in
  `python/pyproject.toml` because they run from there
- `prepare` runs `pnpm -C python setup` only when `uv` is on the PATH, so Node-only CI jobs work

## Adding a section

1. Create `<section>/package.json` (private, `@fairspec/<section>`) with `test`/`check:types`/`test:unit`
   scripts as they apply; add it to `pnpm-workspace.yaml` `packages`
2. Add the section to the root `build`/`check:types`/`test:unit`/`test` chains as
   `pnpm -C <section> <script>`, in dependency order
3. Add a `changes` filter and a gated job in `.github/workflows/test.yaml`, and list the job
   in the final `test` job's `needs`
4. If it ships, add a package to `.release/config.json` (component = section name, tags
   `<section>-vX.Y.Z`) and an entry to `.release/manifest.json`, plus a publish job in
   `release.yaml` gated on `steps.release.outputs['<section>--release_created']`
5. Add a row to the section tables in the root `AGENTS.md` and `README.md`, add the section to
   `SECTIONS` in `.scripts/-test/docs.unit.ts`, and write its conventions into a
   `.agents/skills/<section>-development/` skill listed in the `AGENTS.md` skills table — never a
   section `AGENTS.md`, which the docs guard rejects

## Releases

- `separate-pull-requests: false`: one combined Release PR for every section, on branch
  `release-please--branches--main`. Merging it tags and publishes each section it lists, so
  the standard and the libraries that bundle its profiles always ship together; a
  library-only fix is a Release PR listing only that library
- `extra-files` paths are relative to the section directory
- `release-as` pins one component's next version (typescript is pinned to `0.13.1` because
  npm already holds a partial `0.13.0`; rust is pinned to `0.1.0`, its first release); delete
  the key once that release is merged, or every later Release PR keeps proposing the same
  version
- Binaries attach to their section's own release (`desktop-v…`, `rust-v…`), named
  `fairspec-<desktop|terminal>-<os>-<arch>-<version>`. In a monorepo `releases/latest/download/`
  points at whichever section released last, so pages link the filtered list
  (`releases?q=rust-v`), never a direct asset
- `.livemark/public/install.sh` (served as `fairspec.org/install.sh`, ported from dpkit's)
  asks Terminal or Desktop on `/dev/tty`, or takes `sh -s -- terminal|desktop`, then picks the newest
  `rust-v`/`desktop-v` tag from the releases API and checks the download against the asset's
  `digest` in that same response, GitHub's sha256 of every upload; release assets carry no
  `.sha256` files of their own. It builds asset
  names itself: rename an asset or add a platform there too. Test it with a stub `curl` on
  `PATH` serving fake releases, under `dash`
- The libraries and the Rust port bundle `standard/profiles/` (refs resolved to `latest`) in
  `typescript/metadata/profiles/`, `python/metadata/fairspec_metadata/profiles/` and
  `rust/metadata/profiles/`, and pin `FAIRSPEC_VERSION` in their `settings` to
  `standard/package.json`'s version. `pnpm sync:profiles` (`.scripts/@sync.ts`) writes all
  three; the guard fails while any drifts. A change to what a column may contain also reaches
  each twin's column models, which parse descriptors independently of the profile
- `release.yaml`'s `profiles` job runs on the Release PR: `pnpm generate:profiles`
  (`.scripts/@generate.ts`) writes `.livemark/public/profiles/{latest,<version>}`, then
  `pnpm sync:profiles` bumps the libraries' `FAIRSPEC_VERSION`. Its `git add` must list every
  folder the sync writes, `rust/metadata` included: a folder left out stays on the old version
  and fails the post-merge guard, so nothing tags. When the standard is not in
  the release its version already has checksums, so the generator skips and nothing changes
- A publish job that fails after its tag exists never runs again on push: release-please has
  nothing left to tag. Run `release.yaml` by hand (`gh workflow run release.yaml -f
  sections="python rust"`): it skips release-please and publishes those sections at their
  manifest version, from their existing tags. Every publish step must tolerate a partial earlier
  run — `uv publish --check-url` skips wheels already on PyPI, pnpm skips published versions
- Release assets go up with `gh release upload --clobber`, never an action that edits the
  release: editing moves its target to the run's ref, which the workflow token may not do once
  that ref carries workflow changes the tag lacks ("Resource not accessible by integration")
- A `release-as` pin in `.release/config.json` holds for one release only: remove it once that
  version is tagged, or the next Release PR proposes the same, already tagged, version again
- Never write `<placeholder>` in a commit subject or body line: release-please escapes it in
  the Release PR, then un-escapes it when it re-parses the body at release time, and the bare
  tag swallows every section after it — they go untagged and one body passes GitHub's 125000
  limit. Write `{placeholder}` or a backticked word instead
- The Release PR runs no CI (its pushes use `GITHUB_TOKEN`), so the published-profiles guard
  (`.scripts/-test/profiles.unit.ts`) gates it after the merge instead: the folder for
  `standard/package.json`'s version must exist and `latest/` must equal it. Merging before
  the profiles commit lands fails the post-merge `test` job, and release-please never tags
- A published `<version>/` folder never changes. `.livemark/public/profiles/checksums.json`
  records every file's sha256, the guard fails on any mismatch, and the generator skips a
  version that already has an entry, so it writes only a new version's. Changing an existing
  entry is the one way through, so review it as such
- `release.yaml` runs one at a time (`concurrency`, `cancel-in-progress: false`). Never let it
  cancel: release-please tags before the publish jobs run, and a later run only publishes
  what it tagged itself, so a run cancelled in between leaves a tag that never ships
- npm and PyPI trusted publishing is bound to repo `datisthq/fairspec`, workflow
  `release.yaml` and environment `release` — renaming any of them breaks publishing

## Website

- One site on fairspec.org. Each language is an article section under its prefix
  (`/python/`, `/typescript/`); library pages live under `/<lang>/library/`, CLI pages under
  `/<lang>/terminal/`. A doc's URL is its `path:` frontmatter, not its file location
- No article sits at a section prefix: livemark nests every article under the one at its
  parent path, so a README at `/python/` would swallow the whole sidebar. The language READMEs
  live at `/<lang>/getting-started/`, and `worker.ts` 301s the bare `/<lang>/` there
- Landing pages are routes in `.livemark/routes/` (`index.tsx`, `cli-tool.tsx`,
  `mcp-server.tsx`, `desktop.tsx`), each a `type: "custom"` section in
  `livemark.config.ts` in that nav order; the nav and h1 say "CLI" and "MCP", not "CLI Tool" or
  "MCP Server". A landing that covers the languages (`cli-tool.tsx`, `mcp-server.tsx`) holds
  one page-level `Language` (Python, TypeScript, Rust) driven by `Landing.tsx`'s
  `LanguageTabs`, the pill passed as `switcher` above the install section's title (fireargs'
  pattern) — never a per-window toggle. Rust has no docs section, so its docs links fall back
  to Python's. Show only commands that run unchanged on every CLI — check each against each
  `--help` output, since the language docs can lag the code (all take `-d/--dataset`,
  `-r/--resource`)
- Every landing copies livemark.dev's own landing exactly (livemark's `livemark-landing`
  skill): Hero → `SplitSection` (points beside a window) → `FeatureGrid` → tinted
  `ShowcaseSection` (two windows) → `SplitSection reverse` with links → `FinalCta` → `Datist`.
  Interactive widgets (install tabs, platform tabs) live in the split windows. A
  custom route renders bare, so each draws its chrome: `<Banner />`, `<Header />`, `<main>`,
  `<BackToTop />`. `<Banner />` is `.livemark/components/Banner.tsx`, which replaces
  livemark's config-driven one on purpose (as irondocs does): a one-line technical-preview
  strip, shortened below `sm`, the whole strip one link to Discussions
- The hero is livemark's: a `HeroCarousel` bleeding to `xl:w-[60rem]`, 16:10 slides, `lg:pt-8 lg:pb-14` so title and
  window sit high on the first screen, and a source chip hanging off the frame's
  bottom-left corner (`lg:-bottom-10 lg:-left-10`, as irondocs). Slides are markup (`content`), never images
  of text: terminal sessions of real CLI and MCP runs (**`landing-terminals`**) and, on home,
  the annotated `dataset.json`; only Desktop's is an image, the app itself. The
  home hero shows the standard and the tools (CLI, MCP, skills, Desktop), not library code.
  Under its actions the home hero has an install card (`Hero`'s `install` prop, as htmlpress):
  one `$ command target` row per channel — `install.sh`, PyPI, npm, crates.io — hidden below `sm`
- Shared pieces live in `.livemark/components/Landing.tsx` (layout) and `Panes.tsx` (the
  terminal sessions and the showcase samples), imported relatively: a new file under `.livemark/components/` must not take a
  livemark component's name (`Section.tsx` would replace livemark's), and
  `livemark/components/<new>` resolves in the build but not for `tsgo`
- Window output on the page (showcases) is real too: rerun the command on the sample
  `members.csv`/`broken.csv` in `.agents/skills/landing-terminals/samples/` and paste it
- `.livemark/.target/` is livemark's generated mount, gitignored and excluded from types and
  fmt. `.livemark/styles/general.css` is an escape of livemark's: when a livemark upgrade adds
  tokens (the build fails on an unknown utility such as `bg-positive/15`), re-copy it from
  `node_modules/livemark/source/styles/general.css` and keep only the bordered `.prose table`
  rules at its end
- The `fairspec-*` skills in `.skills/` are published by the site (`skills:` in
  `livemark.config.ts`) under `/.well-known/agent-skills/`, so `npx skills add https://fairspec.org`
  installs them; their docs are the `Agent Skills` article in the Python and TypeScript
  sidebars (`<lang>/project/docs/agent-skills.md`, `order: 5`), not a header section
- Changelogs are articles, not `type: "changelog"` sections: each article section includes its
  `<section>/CHANGELOG.md` and patches it to `<prefix>changelog/` with `order: -1`, so it is
  the last item of that section's sidebar. One page per changelog, no per-version pages
- livemark (0.32+) compiles every `.md` as plain Markdown: raw HTML works, JSX and `{…}`
  expressions do not. Keep it that way — release-please copies commit text such as `\p{..}`
  into the changelogs verbatim, which MDX rejects and fails the whole site build. A page that
  truly needs JSX opts in with a patch's `article: { format: "mdx" }`
- Cloudflare Workers Builds deploys the site. `wrangler.jsonc` `build.command` runs
  `pnpm build:site` before every `wrangler versions upload`, so the deploy never depends on the
  dashboard's build command; root `pnpm build` builds the packages, not the site
- No section sets `siteLink`; the site title always links to `/`
- The retired subdomains (`python.`, `typescript.`, `application.`) are custom domains of the
  same Worker; `worker.ts` 301s them to the mapped path. When a doc's path changes, add the old
  path to `mapPath` (subdomain URLs) or `MOVED` (fairspec.org URLs) if the old URL was ever
  public; any `<prefix>changelog/<version>/` 301s to its one changelog page
- Google Search Console (domain property `fairspec.org`) is the list of URLs that were ever
  public: before removing or renaming pages, replay its indexed and not-indexed URLs through
  `worker.ts` against the `.livemark/build/client` build and fix any that end on a 404
