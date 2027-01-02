# Merging upstream OpenCode 2

The fork tracks `upstream/dev` on `dev`; use `origin/dev` for ordinary fork diffs
and PR targets. Continue an existing merge in place rather than starting another
update/build helper while `MERGE_HEAD` exists.

## What V2 means

OpenCode 2 changes the plugin API, server/client contracts, and terminal client
configuration. Runtime code moved out of the former `packages/opencode` monolith:

| Owner                                                  | Current location               |
| ------------------------------------------------------ | ------------------------------ |
| Public domain/config schemas                           | `packages/schema`              |
| Session execution, config, permissions, tools, plugins | `packages/core`                |
| HTTP endpoint contracts                                | `packages/protocol`            |
| HTTP implementation and assembled `HttpApi`            | `packages/server`              |
| Generated Effect/promise clients                       | `packages/client`              |
| CLI/build and terminal UI                              | `packages/cli`, `packages/tui` |
| SDK composition                                        | `packages/sdk`                 |

See [V2 contracts](v2/README.md) and the
[migration guide](../services/site/src/docs/content/migrate-v1.mdx). Code under
`core/src/v1` is compatibility code, not the active V1 runtime. A filename containing
`v2` by itself is not evidence that a fork hook remains active.

Keep runtime dependencies directed from Schema to Core/Protocol and then Server.
Client may use Schema/Protocol but not Core/Server; SDK composes the layers.

## Resolution and verification

1. Record the two exact heads before completing the merge:

   ```sh
   merge_ours=$(git rev-parse HEAD)
   merge_upstream=$(git rev-parse MERGE_HEAD)
   git diff --name-only --diff-filter=U
   ```

2. Read root/package `AGENTS.md` and, when present, local `CLAUDE.md` and
   `CLAUDE-MERGE.md`. Resolve upstream structure first, then preserve fork behavior
   at the new call sites. Do not restore obsolete wrappers solely to eliminate a
   conflict. Keep private overlay documents out of public commits.

3. Install dependencies **before checking**:

   ```sh
   bun install
   ```

   Use the Bun version pinned in root `package.json`. An older Bun can rewrite
   lockfile resolution/hoisting even when no dependency change was intended;
   inspect install-only changes rather than staging them automatically.

   `opencode-local` uses Bun from the caller's `PATH` and validates it before
   installing dependencies. It must not prepend `.scripts/runtime`: that ignored
   directory may contain an older Bun left behind after an upstream version bump.

   Changes to workspace manifests, lockfiles, patches, or package additions can
   otherwise produce cascades of misleading missing-module/implicit-any errors.
   Inspect the dependency's actual resolution: historical `@opencode-ai/*` names
   can refer to vendored `file:` tarballs rather than a same-named workspace.

4. If Protocol, public Schema shapes used by the API, or Server `HttpApi` changed,
   regenerate from the merged source, including cleanly merged upstream changes:

   ```sh
   rustfmt --version
   (cd packages/protocol && bun run generate)
   (cd packages/client && bun run generate)
   ```

   Protocol also generates the API skill. Client generation can exit successfully
   while skipping Rust when rustfmt is missing. Check for the Rust endpoint count,
   inspect `packages/cli-rs` including plugin declarations and compatibility code,
   and run both packages’ `bun run check:generated` after staging. Check hand-written
   Rust constructors when adding fields, including the inbox row conversion.

   Do not hand-edit generated client files or use the retired
   `packages/sdk/js/src/v2/gen` workflow. A conflict in generated types is resolved
   by fixing their source contracts first, then running the generator and staging
   its output. Do not combine the generated conflict blocks manually. Git keeps
   the path marked unmerged until the regenerated file is staged.
   This also applies to the minified `packages/cli-rs/crates/plugin/src/pipe/compat.js`.
   Check for the `js-host: compat.js` output after the Rust endpoint count.
   If rustfmt fails there, check its version inside `packages/cli-rs` where
   rustup applies the package toolchain pin.

5. Audit additions and renames **before committing**, even when Git reported only
   a few conflicts:

   ```sh
   git diff "$merge_ours" "$merge_upstream" --diff-filter=RA --name-status -- packages/
   git diff "$merge_upstream" --name-status -- packages/
   ```

   Confirm every upstream added/renamed destination exists in the resolution and
   contains the new behavior. The second diff reveals retained fork changes and
   unexpected missing upstream files. Review deletions separately; fork-only files
   absent upstream can be intentional. New network/spawn routes need security
   review even if they merged cleanly.

   After staging, run `python3 script/merge-audit.py` from the repository root.
   It compares the index to both heads and their merge base. Missing upstream
   paths, unresolved entries and unstaged package edits fail the check. Review
   every reported customization that disappeared or moved. A retained file can
   still lose one hook. After committing, use `python3 script/merge-audit.py HEAD^1 HEAD^2`
   with the same index to repeat the comparison.

6. Sweep tracked source for markers, then run the canonical checks and focused tests:

   ```bash
   git grep -n -E '^(<<<<<<< |=======|>>>>>>> )' -- '*.ts' '*.tsx' '*.md' '*.json' '*.jsonc' '*.sh'
   bun run check
   bun run lint:changed "$merge_ours"
   (cd packages/core && bun run typecheck:tsc)
   # Bash, after staging. Exercise the fork delta plus unchanged upstream callers.
   (
     cd packages/core || exit 1
     mapfile -d '' tests < <(git diff --cached --relative --no-renames --diff-filter=AM \
       --name-only -z "$merge_upstream" -- 'test/*.test.ts')
     (( ${#tests[@]} )) || exit 1
     bun run script/test.ts "${tests[@]}" \
       test/effect/keyed-mutex.test.ts test/plugin/home-memory.test.ts \
       test/codemode.test.ts test/codemode-execute-options.test.ts \
       test/session-title.test.ts test/model-resolver.test.ts test/usage-limits.test.ts \
       test/plugin/models-dev.test.ts test/config/reload.test.ts test/command.test.ts
   )
   (cd packages/tui && bun run test test/config-v2.test.tsx test/component/dialog-model.test.tsx \
     test/prompt-autocomplete-mount.test.tsx test/prompt/autocomplete.test.ts test/cli/cmd/tui/model-options.test.ts)
   (cd packages/server && bun run test test/media.test.ts test/session-form.test.ts \
     test/push-routes.test.ts test/session-shell.test.ts test/shell-machine-cwd.test.ts)
   ```

   Review marker matches: some fixtures intentionally contain markers. Run changed
   tool/session/server tests as appropriate. Core's runner isolates HOME and XDG;
   config tests also walk ancestors, so an unrelated `.agents` or `.claude` directory
   above the temporary root can contaminate expectations. Use a clean temporary
   root outside any checkout. In particular, `FileAccess` uses `Project.root`
   for saved external-directory permissions. A scratch directory inside the
   checkout makes the patch move test inherit the repository root instead of
   the fixture directory. Network fixtures require permission
   to bind loopback ports. Read `.opencode/skills/unit-tests/SKILL.md` before changing
   tests. Tests must run from package directories.

   Local checks use `bun check`; CI/publishing also use the official TypeScript
   compiler. Run `bun run typecheck:tsc` in an affected package when checking that
   path, and treat it as authoritative if the compilers disagree.

   When media admission/storage or its public routes change, also run Core's
   prompt/projector tests and Server's `test/media.test.ts` and
   `test/session-form.test.ts`. Verify command metadata survives both inline
   attachments and stored media references.

   When catalog loading changes, check both the default endpoint and custom
   mirrors. Denied initial population and forced refresh must leave HTTP untouched;
   an allowed mirror's legacy fallback and cached/bundled catalogs must still work.

7. Review the resolved diff, stage only intended files, verify no unmerged entries
   remain, and finish with a conventional merge message:

   ```sh
   git diff --check
   git diff --cached --check
   git diff --name-only --diff-filter=U
   git commit -m "chore: merge upstream/dev and preserve security hardening"
   ```

   Upstream patch files can trigger whitespace warnings on their context lines.
   Verify those files are byte-identical to the recorded upstream head before
   attributing the warnings to upstream; keep the rest of the diff clean. Do not
   strip patch context whitespace to silence the check, since that can break
   dependency installation.

   Publishing is separate from local resolution. No Changesets are used.

## Local helper recovery

`opencode-local` snapshots its running script in memory so a merge that updates
the launcher cannot change the commands an already running shell reads. It also
checks for an existing `MERGE_HEAD` before stashing or starting another merge.
That recovery branch waits for resolutions to be staged and then commits them;
it does not run the generator, security tests, or repository checks for you.

Keep the conflict prompt waiting while resolving and verifying the merge in a
second terminal. Complete these checks before letting the helper commit, or
finish the merge manually and use `./opencode-local --no-update --no-run` to
install/build afterwards. `--no-build` skips both install and build. An interrupted
run can leave its original stash or temporary skip-worktree state to recover;
restarting the helper does not reconstruct that previous process's bookkeeping.
Inspect leftover `opencode-local: pre-merge stash ...` entries before restoring or
dropping them, including any untracked content. Stash-pop conflicts use
`Updated upstream` / `Stashed changes` marker labels.

For an unexpected Bun-version error, compare `command -v bun`, `bun --version`,
and root `package.json`'s `packageManager`. An old executable earlier in `PATH`
can select the wrong runtime without installing or downgrading anything. The
launcher validates Bun before dependency installation; never fix a version error
by prepending an older cached `.scripts/runtime` directory.

## Fork hooks to preserve

Paths in this table are relative to `packages/core/src` unless qualified.

| Concern                        | Implementation and active callers                                                                                                                                                                                             |
| ------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Config compatibility           | `packages/schema/src/config{,/security,/provider}.ts`, `config/normalize.ts`, `v1/config/migrate.ts`; keep security/provenance/restriction and provider override fields                                                       |
| Managed precedence             | `config.ts` keeps managed settings last; `Config.latest` consumers must use that effective value                                                                                                                              |
| URL policy and auditing        | `util/security.ts`, `util/network.ts`, `util/audit.ts`; check callers, not only definitions                                                                                                                                   |
| Instructions                   | `config/plugin/instruction.ts`; preserve upstream glob/home-path handling, watchers, explicit sources, and reload caching; check policy before fetch and evict denied cached content                                          |
| Skills                         | `config/plugin/skill.ts` passes security into `skill/discovery.ts` for catalog and file downloads                                                                                                                             |
| Console Library                | `plugin/provider/opencode.ts` checks skill bundle URLs against the latest Location config before shared-cache reads and downloads, rejects redirects, and sanitizes inline instructions                                        |
| Search                         | Six providers declare endpoints to `plugin/websearch/provider.ts` before execution, including TinyFish initialization. Console search has its own gate in `plugin/provider/opencode.ts`                                                                  |
| Fetch                          | `codemode/fetch.ts` checks the latest Location policy before permission and on redirects. Image and video tools check reference URLs before download or provider use.    |
| Voice                          | `voice.ts` gates OpenAI, OpenCode-hosted GPT-Live, xAI, and Gemini Live setup requests with Location config; do not rely on provider registry filtering                                                                       |
| Provider restriction/discovery | `plugin/provider/restrict.ts`, `plugin/provider/autodiscover.ts`, `plugin/provider/discovery.ts`, and registrations in `plugin/internal.ts`; restriction remains guarded against plugin removal                                                               |
| Catalog                        | `models-dev.ts` guard and registration in `config.ts`; bundled snapshot now exists and can remain usable with network refresh disabled                                                                                        |
| Shell                          | `shell.ts` must call `shell/sandbox.ts` before Environment spawn; tool/plugin/shell keeps command guard and post-approval audit                                                                                               |
| Command restrictions           | `session/command.ts`, `session/prompt.ts`, Schema, inbox/projector and SessionStore preserve `command`; `file-write.ts` guards edit/write, and shell/patch/subagent/image-generation/artifact tools call `tool/command-guard.ts` |
| Provenance                     | `provenance.ts`, `plugin/internal.ts`, tool execute hooks and current session event names                                                                                                                                     |
| Other fork behavior            | Provider `system_prompt` in `plugin/provider-prompt.ts`, prompt/review/learn commands, shared retry delay cap in `model-retry.ts` plus the post-plugin cap in `session/runner/retry.ts` |

The [security analysis](../SECURITY-ANALYSIS.md) documents coverage limits. Neither
URL hooks nor shell namespacing cover every V2 network/process path.

## Current merge boundaries at `d269e018b6`

- The five model optimizers are upstream code. Register `ProviderPromptPlugin` once
  after them and before identity. Test an unknown model, replacement and append
  rules, and explicit agent system text. The generic `/prompt` command displays
  configured inputs including the selected agent's instructions. It cannot show
  the complete rendered request. Keep Plan on upstream defaults. For optional
  guidance see [the agent transform](../FORK-CHANGES.md#optional-plan-guidance).
- Keep provider restriction in the guarded post group. Autodiscovery stays a
  separate opt-in plugin. Check the combined catalog after configuration reload.
  Voice now receives `AIHttpClient` and wraps its actual request with
  `HttpClient.transform`. The old request executor has gone away.
- Keep command metadata in Schema, admission and projection. Apply the guard at
  the common operation before doing work, including directory-backed artifact
  publication and the caller shared by both cross-session tools. Update the
  unattended deny list in `automation/code.ts` using Code Mode's qualified names.
- Preserve config in `CodeModeTool.create` and `check`, including the shared
  execution context used for durable runs. Retain the run ID, handoff, direct
  offers and REPL services. Check initial and redirected URLs in both fetch paths.
  The REPL stores bindings in SQLite. Home memory is a separate plugin with a
  shared files workspace and daily maintenance. Test both independently.
- Keep foreground decisions with request preparation, job promotion and shell
  start/wait. The direct upstream ten-minute cap is a wait before backgrounding.
  A foreground-only direct call stops at its requested timeout instead. Code Mode
  timeouts stop the command. Foreground-only models cannot start persistent shells
  and retain a two-hour Code Mode cap. Other models follow upstream Code Mode
  semantics, including zero for no timeout. Reattachment
  after restart remains a separate behavior. Keep the inference lock around
  stream consumption. AI SDK routes need the configured backend because their
  API URL is synthetic.
- The model picker has one `emptyView`. Check the timed sign-in spinner, an empty
  catalog and a missing catalog separately. The launcher passes mouse switches
  to V2 `config/index.tsx` through `OPENCODE_DISABLE_MOUSE`. Check both
  launchers with no flag and no variable set. They must leave the variable
  unset so V2 honors the TUI setting (on by default). Check `--mouse` and
  `--no-mouse` against opposite environment values as well.
- Check dispatcher compatibility with `python3 native_smoke.py --batch` from
  `script/session-dispatcher` using its isolated server and fixture provider.
  This complements the Python fixtures. It does not exercise a live deployment.

The dated sections below record earlier migrations. Current callers and tests
take precedence over superseded API names and coverage notes.

## October 2026 merge lessons

The `ebed9529f3` → `07bbd0fd16` merge conflicted in instruction loading, instruction
path documentation, and TinyFish imports. Upstream instruction loading now caches
remote content and retains it on transient fetch failure. Putting the policy check
inside that fallback would retain content after a policy denial: validate before
fetch/fallback and return no cached content on denial.

TinyFish adds an authenticated MCP handshake; keep the check before its first
request. The cleanly added Voice service also introduced an outbound path outside
provider filtering, requiring its own request gate. The rename/add audit is what
makes those changes visible even when they produce no conflict markers.

The subsequent merge to `501b15af26` extracts retry scheduling into `model-retry.ts`,
used by both session steps and buffered generation. Preserve the fork's 61-second
provider delay cap there, and keep the final cap after session retry plugins can
override the delay. Keeping only the session cap would leave buffered generation
with upstream's 15-minute maximum.

The merge to `450e7b9241` changes the AI package's Effect entry point to
`@opencode/ai/effect`. Update fork-only callers too: Git can leave their old imports
untouched. Public prompt types are now plain Schema structs; keep `command` in
prompt preparation, stored inbox/message shapes, and projector delivery without
restoring retired class wrappers. Regenerate conflicted client types from source.

That merge also adds Console-hosted search and a hosted GPT-Live fallback. Gate
the actual destination URL, including the hosted fallback, and test that denial
leaves the HTTP transport untouched. Console account/config/usage requests remain
outside these gates. Re-check background title and compaction model selection
and document its limits in the [privacy review](../SECURITY-ANALYSIS.md#model-routing-and-privacy-review-2026-10-25).

The merge to `7359a48573` moves prompt preparation, revert commit, and admission
into one Location-services acquisition in `session/session.ts`. Keep that owning
scope rather than restoring the old inner `Instance.provide` in
`session/prompt.ts`. `session/command.ts` now runs activation and command execution
inside its session's Location scope as well. Preserve the fork's `command` field
at command invocation, prompt-hook input, and inbox payload construction. A clean
typecheck cannot detect a missing optional field: exercise `/review` and `/learn`
through actual preparation/admission/delivery as well as the tool guards.

That merge also extends media blob admission, storage and client reads. Stored
and media-view schemas inherit the command field from the public prompt/message
schemas; preserve those spreads and projector delivery. Regenerate the client for
the new media API and check that both inline and stored-attachment paths retain
the fork metadata. The new catalog build helper reads the committed snapshot or
an explicit `OPENCODE_MODELS_SNAPSHOT` file; release snapshot fetching is separate
from the runtime `ModelsDev` URL guard.

The merge to `7ad676b0c7` changes runtime catalog fetching to
`/experimental/v2.0/api.json?type=chat,decision,image`. Custom mirrors fall back to
`/api.json` only after a 404; legacy files are converted by `models-dev/v1.ts`.
Keep `registerGuard` and the policy check at the start of `fetchApi`, before both
the new request and its fallback. Do not restore the old normalization types or
leave a second `fetchApi` definition when resolving the conflict. Cache keys are
now versioned, and catalog API v2 is distinct from the OpenCode 2 runtime migration.

That merge also moves client generation from `script/build.ts` to
`script/generate.ts`; continue using the stable `bun run generate` command. Package
publishing scripts become `script/pack.ts`, desktop scripts move from `scripts/`
to `script/`, and release orchestration is in `.github/workflows/release.yml` and
`.github/release/`. Audit local helpers for references to retired paths. The local
CLI build remains `packages/cli/script/build.ts --single --skip-install`.

The merge to `6007274795` renames GUI extensions to plugins and adds image
generation, goals, and scheduling. Verify every renamed destination across all
packages, then review new tools for fork hooks. Image reference downloads need
the URL gate, and image generation must respect `/review` and `/learn` before
starting paid work. Keep the webfetch redirect permission checks alongside the
fork's initial URL gate and output sanitization; redirect URL policy remains a
separate coverage gap.

Console search now requires the Console config to select the provider. Security
tests that replace that config must pass the provider ID explicitly so they
exercise the URL gate rather than fail during default-provider selection.

The merge to `a5518690fc` adds `SharedCache` and experimental artifacts, renames the
Code Mode web extension to `codemode/fetch.ts`, and adds the Claude Agent provider.
Keep both `SessionStore` and `SharedCache` in the plugin test fixture; the former
feeds the fork command guards and the latter supports upstream provider refresh.
Artifact create/update/delete must respect `/review` and `/learn`; reads remain
available. Code Mode fetch must receive the registry's Location config and check
its latest URL policy before permissions or transport. Redirect policy remains a
separate gap. The Claude Agent provider routes offered tools back through OpenCode,
but its child process's network and transcript storage remain outside these gates.
Upstream now permits local config to override Console-supplied providers; keep the
fork restriction transform after those overrides so it checks the effective provider
settings.

## November 2026 merge lessons

The merge to `97a71f0cc6` replaces the local Bun and Node SQLite adapters with the
Effect packages. Their statement preparation already runs inside the typed-error
boundary; retain that behavior rather than restoring the removed adapter to keep
the fork's preparation-error fix. Check both runtimes and interrupted transactions.

Console Library adds skill bundle downloads and inline remote instructions.
Check the latest Location URL policy before each skill download and sanitize the
inline instruction content. Keep upstream's redirect rejection and in-memory
`skill://` files, including permission checks. Console config/account requests
remain outside the URL gate; sanitizing inline content does not gate that request.

The merge to `fff729917e` shares Console skill downloads across Locations and
extracts web-search registration and file-writing helpers. Check the Location URL
policy before reading the skill cache as well as inside its download: the shared
cache can otherwise return an allowed Location's copy or retain it after a failed
load. Keep search gates in the provider executors, before TinyFish initialization.
`FileWrite.target` must enforce the command guard before external approval, with
`SessionStore` explicitly in its service dependencies. Keep image URL policy in
the new `readImage` path and discard the retired `readBytes` helper.

The merge to `d33b578333` replaces Schedule with Automation and adds experimental
Code Mode filesystem APIs. Retain Schedule's timing-test synchronization in the
corresponding Automation tests. Code Mode's file APIs can reuse a read handle,
so apply the command guard in `FileWrite.authorize` as well as before external
approval in `FileWrite.target`. Model-facing automation mutations and video
generation also use the command guard, and the video tool checks reference URLs
before handing them to a provider. Shell's per-model foreground setting applies
to both native and Code Mode shell calls, with their respective default timeouts.

## December 2026 merge lessons

The merge to `428ec20575` makes Code Mode and shell calls durable when
`full_codemode` is enabled. Preserve the Location config when launching or
resuming a script and pass the fork's sandbox wrapper program to both the
daemon and the refactored Environment spawn paths. Keep the command guard and
audit before spawn. The foreground shell permit spans start and wait, and the
ordinary session job cannot promote those commands. The server's existing
restart recovery can move pending calls to background jobs.

The AI runtime now exposes `model.api` in place of `model.route`. Keep the
foreground inference queue keyed by the actual request endpoint and cache
affinity, with the configured endpoint fallback for AI SDK providers. New
sessions without a configured model can follow the latest unarchived top-level
session across projects, subject to the effective Location model catalog.

`home_memory` defaults to on in local and dev builds and off in releases.
See the January notes for model-specific `full_codemode` defaults. Full Code Mode saves suspended
scripts in the local cache and exposes a smaller catalog of pinned tools and
namespaces. Home memory queues maintenance after a day when it finds recent
conversation text. It can run from any active local Location and uses normal
model selection for its archived session. Explicit model settings still take
precedence over the new fallback. MCP reconnect and cached-tool behavior is now
always enabled, so `-mcp_resilience` no longer switches it off.

Keep the notification relay origin and callback path checks when integrating
mobile push changes. Custom relay origins are supplied through server options.

At `b9a3da26d7`, Core uses the AI package's `Retry.schedule`. Keep the fork's
61-second cap for both provider and plugin delays. Pass `retry: false` on
Core-managed calls so the AI layer cannot retry inside a serialized attempt.
For buffered generation, wrap each attempt with `ModelInference.serialize`
before applying `ModelRetry.retry` so backoff releases the inference slot.

Code Mode's execution service carries both Location config and the optional
progress callback. Preserve config on paths without progress tracking too.
Check initial and redirected URLs in `codemode/fetch.ts`. In session model
requests, pass the final `executable` definitions to tool execution and provide
`Tool.RequestModel` during both context hooks and execution. Core tests now
import AI test helpers from `../../ai/test/lib/testing`.

Check fork-only callers even when the path audit is clean. Inference now
accepts `TextRequest`. Session context emits tool guidance separately via
`SessionSystemPrompt.instructions`, so strip the legacy
`${OPENCODE_TOOL_GUIDANCE}` placeholder from provider templates and leave
explicit agent prompts alone.

## January 2027 merge lessons

At `10a24bf71f`, shell and patch always register pinned Code Mode metadata.
Session context and model requests resolve `flags.fullCodeMode(model)`.
The global flag can be enabled while a particular model uses direct tools.
Keep the shell and patch command guards on the execution paths, and retain
shell output for re-reading based on `context.codemode`. In shell tests,
combine upstream's direct snapshot and `-full_codemode` override with the
fork's `SessionModelTransport.node` in the production layer. Request
`tools.direct` for shell in the fork's background schema test too. A default
snapshot can omit shell from direct definitions even after registration.

Keep the fork's Effect generator for shell start. It reads `RequestModel`
and acquires the per-session foreground permit. Preserve upstream's durable
notification handling too. Cancellation discards the job and clears pending
notifications, while a failed completion admission leaves the row for recovery.

Session generation now calls `context.preview` and uses `Token.scale(model)`
for added content. Keep `ModelInference.serialize` inside the retry boundary.
Stateless Code Mode calls moved from `llm()` to `tools.generate.text`.
Check `tool/plugin/text-generate.ts` and `test/codemode-agents-e2e.test.ts`
when reviewing permissions and schema retries.
