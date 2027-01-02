import fs from "fs/promises"
import path from "path"
import { describe, expect } from "bun:test"
import { Effect, Exit, Layer, Tracer } from "effect"
import { FileMutation } from "@opencode/core/file-mutation"
import { CodeModeTool } from "@opencode/core/codemode/tool"
import { Database } from "@opencode/core/database/database"
import { FileWrite } from "@opencode/core/file-write"
import { Config } from "@opencode/core/config"
import { Flag } from "@opencode/core/flag"
import { Formatter } from "@opencode/core/formatter"
import { AppNodeBuilder } from "@opencode/core/effect/app-node-builder"
import { LayerNode } from "@opencode/util/effect/layer-node"
import { Environment } from "@opencode/core/environment/index"
import { Location } from "@opencode/core/location"
import { FileAccess } from "@opencode/core/file-access"
import { Permission } from "@opencode/core/permission"
import { Project } from "@opencode/core/project"
import { ProjectTable } from "@opencode/core/project/sql"
import { AbsolutePath } from "@opencode/core/schema"
import { Session } from "@opencode/core/session"
import { SessionMessage } from "@opencode/core/session/message"
import { SessionMessageTable, SessionTable } from "@opencode/core/session/sql"
import { Tool } from "@opencode/core/tool"
import { WriteTool } from "@opencode/core/tool/plugin/write"
import { transformEnvironmentFiles } from "./fixture/environment"
import { location } from "./fixture/location"
import { tmpdir, withTempDir } from "./fixture/tmpdir"
import { makeLocationNode } from "@opencode/util/effect/app-node"
import { testEffect } from "./lib/effect"
import { permissionLayer } from "./lib/permission"
import { noToolCalls, toolIdentity, executeTool, registerToolPlugin, toolDefinitions } from "./lib/tool"

const writeToolNode = makeLocationNode({
  name: "test/write-tool-plugin",
  layer: Layer.effectDiscard(registerToolPlugin(WriteTool.Plugin)),
  deps: [Tool.node, FileWrite.node, Config.node, Flag.node],
})

const sessionID = Session.ID.make("ses_write_tool_test")
const makeWriteFixture = () => {
  const fixture: {
    assertions: Permission.AssertInput[]
    reads: Array<{ target: string; length?: number }>
    writes: string[]
    denyAction?: string
    onAssert?: (input: Permission.AssertInput) => void
    formatFile: (target: string) => Effect.Effect<boolean>
  } = {
    assertions: [],
    reads: [],
    writes: [],
    formatFile: () => Effect.succeed(false),
  }

  const permission = permissionLayer({
    assert: (input) =>
      Effect.sync(() => {
        fixture.assertions.push(input)
        fixture.onAssert?.(input)
      }).pipe(
        Effect.andThen(
          input.action === fixture.denyAction
            ? Effect.fail(
                new Permission.BlockedError({
                  rules: [],
                  permission: input.action,
                  resources: input.resources,
                }),
              )
            : Effect.void,
        ),
      ),
  })

  const formatter = Layer.mock(Formatter.Service, {
    file: (target) => fixture.formatFile(target.absolute),
  })

  return Object.assign(fixture, { permission, formatter })
}

const withTool = <A, E, R>(
  directory: string,
  fixture: ReturnType<typeof makeWriteFixture>,
  body: (registry: Tool.Interface) => Effect.Effect<A, E, R>,
) => {
  const activeLocation = Layer.succeed(
    Location.Service,
    Location.Service.of(location({ directory: AbsolutePath.make(directory) })),
  )
  return Effect.gen(function* () {
    const registry = yield* Tool.Service
    return yield* body(registry)
  }).pipe(
    Effect.provide(
      AppNodeBuilder.build(
        LayerNode.group([
          Database.node,
          Tool.node,
          FileAccess.node,
          FileMutation.node,
          FileWrite.node,
          Location.node,
          Permission.node,
          writeToolNode,
        ]),
        [
          Environment.node.replace(
            transformEnvironmentFiles((files) => ({
              read: (target, options) =>
                Effect.sync(() => fixture.reads.push({ target, length: options?.length })).pipe(
                  Effect.andThen(files.read(target, options)),
                ),
              write: (target, content) =>
                Effect.sync(() => fixture.writes.push(target)).pipe(Effect.andThen(files.write(target, content))),
            })),
          ),
          Location.node.replace(activeLocation),
          Formatter.node.replace(fixture.formatter),
          Permission.node.replace(fixture.permission),
          Config.node.replace(Config.testLayer()),
        ],
      ),
    ),
  )
}

const call = (input: typeof WriteTool.Input.Type, id = "call-write") => ({
  sessionID,
  ...toolIdentity,
  call: { type: "tool-call" as const, id, name: "write", input },
})

const it = testEffect(Layer.succeed(Flag.Overrides, "-full_codemode"))

describe("WriteTool", () => {
  for (const command of ["review", "learn"]) {
    it.live(`enforces /${command} before approval or writes and clears it on ordinary input`, () =>
      withTempDir((tmp) => {
        const fixture = makeWriteFixture()
        return withTool(tmp.path, fixture, (registry) =>
          Effect.gen(function* () {
            const database = yield* Database.Service
            yield* database.db
              .insert(ProjectTable)
              .values({ id: Project.ID.global, worktree: AbsolutePath.make(tmp.path), sandboxes: [] })
              .onConflictDoNothing()
              .run()
            yield* database.db
              .insert(SessionTable)
              .values({
                id: sessionID,
                project_id: Project.ID.global,
                slug: "test",
                directory: tmp.path,
                version: "test",
              })
              .run()
            yield* database.db
              .insert(SessionMessageTable)
              .values({
                id: SessionMessage.ID.create(),
                session_id: sessionID,
                type: "user",
                seq: 0,
                data: { text: "Inspect the files", command, time: { created: 0 } },
              })
              .run()

            expect((yield* executeTool(registry, call({ path: "blocked.txt", content: "blocked" }))).status).toBe(
              "error",
            )
            expect(fixture.assertions).toEqual([])
            expect(fixture.writes).toEqual([])
            expect(yield* Effect.promise(() => fs.readdir(tmp.path))).not.toContain("blocked.txt")
            const existing = path.join(tmp.path, "existing.txt")
            yield* Effect.promise(() => fs.writeFile(existing, "before"))
            const permission = yield* Permission.Service
            const services = yield* CodeModeTool.services
            const codeMode = CodeModeTool.create({
              inventory: { tools: new Map() },
              mode: { full: true, agents: false },
              executeTool: () => Effect.die("The program calls no tools."),
              permission,
              services,
            })
            const result = yield* codeMode.execute(
              {
                code: `const file = Bun.file("existing.txt")
                  return (await Promise.allSettled([file.write("after"), file.delete()])).map(result => result.status)`,
              },
              {
                sessionID,
                ...toolIdentity,
                id: Tool.CallID.make("call_write_guard"),
                progress: () => Effect.void,
                tool: noToolCalls,
              },
            )
            expect(JSON.parse(result.output.output)).toEqual(["rejected", "rejected"])
            expect(fixture.assertions.map((input) => input.action)).toEqual(["read"])
            expect(yield* Effect.promise(() => fs.readFile(existing, "utf8"))).toBe("before")
            expect((yield* executeTool(registry, call({ path: "AGENTS.md", content: "instructions" }))).status).toBe(
              command === "learn" ? "completed" : "error",
            )

            yield* database.db
              .insert(SessionMessageTable)
              .values({
                id: SessionMessage.ID.create(),
                session_id: sessionID,
                type: "user",
                seq: 1,
                data: { text: "Make the change", time: { created: 1 } },
              })
              .run()
            expect((yield* executeTool(registry, call({ path: "allowed.txt", content: "allowed" }))).status).toBe(
              "completed",
            )
            expect(yield* Effect.promise(() => fs.readFile(path.join(tmp.path, "allowed.txt"), "utf8"))).toBe("allowed")
          }),
        )
      }),
    )
  }

  it.live("registers and creates a relative file through FileMutation once", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      return withTool(tmp.path, fixture, (registry) =>
        Effect.gen(function* () {
          expect(yield* toolDefinitions(registry, undefined, { tools: { direct: new Set(["write"]) } })).toMatchObject([
            { name: "write", outputSchema: { type: "string" } },
            { name: "execute" },
          ])
          const settled = yield* executeTool(registry, call({ path: "src/new.txt", content: "created" }))
          expect(settled).toEqual({
            status: "completed",
            output: "Created file successfully: src/new.txt",
            content: [{ type: "text", text: "Created file successfully: src/new.txt" }],
            metadata: {
              files: [
                {
                  file: "src/new.txt",
                  status: "added",
                  additions: 1,
                  deletions: 0,
                  patch: expect.stringContaining("+created"),
                },
              ],
            },
          })
          expect(yield* Effect.promise(() => fs.readFile(path.join(tmp.path, "src", "new.txt"), "utf8"))).toBe(
            "created",
          )
          expect(fixture.assertions).toMatchObject([
            { sessionID, action: "edit", resources: ["src/new.txt"], save: ["*"] },
          ])
          expect(fixture.assertions[0]?.metadata).toMatchObject({
            files: [
              {
                file: "src/new.txt",
                status: "added",
                additions: 1,
                deletions: 0,
                patch: expect.stringContaining("+created"),
              },
            ],
          })
          expect(fixture.writes).toEqual([
            path.join(yield* Effect.promise(() => fs.realpath(tmp.path)), "src", "new.txt"),
          ])
        }),
      )
    }),
  )

  it.live("formats the committed file", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      const target = path.join(tmp.path, "formatted.txt")
      fixture.formatFile = (file) =>
        Effect.promise(async () => {
          await fs.writeFile(file, (await fs.readFile(file, "utf8")).toUpperCase())
          return true
        })
      return withTool(tmp.path, fixture, (registry) =>
        Effect.gen(function* () {
          expect(yield* executeTool(registry, call({ path: "formatted.txt", content: "format me" }))).toMatchObject({
            status: "completed",
            metadata: {
              files: [
                {
                  file: "formatted.txt",
                  status: "added",
                  additions: 1,
                  deletions: 0,
                  patch: expect.stringContaining("+FORMAT ME"),
                },
              ],
            },
          })
          expect(yield* Effect.promise(() => fs.readFile(target, "utf8"))).toBe("FORMAT ME")
        }),
      )
    }),
  )

  it.live("overwrites a relative existing file and reports that it wrote the file", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      return Effect.promise(() => fs.writeFile(path.join(tmp.path, "existing.txt"), "before")).pipe(
        Effect.andThen(
          withTool(tmp.path, fixture, (registry) =>
            executeTool(registry, call({ path: "existing.txt", content: "after" })),
          ),
        ),
        Effect.andThen((settled) =>
          Effect.gen(function* () {
            expect(settled).toEqual({
              status: "completed",
              output: "Wrote file successfully: existing.txt",
              content: [{ type: "text", text: "Wrote file successfully: existing.txt" }],
              metadata: {
                files: [
                  {
                    file: "existing.txt",
                    status: "modified",
                    additions: 1,
                    deletions: 1,
                    patch: expect.stringMatching(/-before[\s\S]*\+after/),
                  },
                ],
              },
            })
            expect(fixture.assertions[0]?.metadata).toMatchObject({
              files: [
                {
                  file: "existing.txt",
                  status: "modified",
                  additions: 1,
                  deletions: 1,
                  patch: expect.stringMatching(/-before[\s\S]*\+after/),
                },
              ],
            })
            expect(yield* Effect.promise(() => fs.readFile(path.join(tmp.path, "existing.txt"), "utf8"))).toBe("after")
            expect(fixture.writes).toHaveLength(1)
          }),
        ),
      )
    }),
  )

  it.live("preserves exactly one BOM when overwriting existing files", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      const preserved = path.join(tmp.path, "preserved.txt")
      const deduplicated = path.join(tmp.path, "deduplicated.txt")
      fixture.formatFile = (target) =>
        Effect.promise(async () => {
          await fs.writeFile(target, `\uFEFF\uFEFF\uFEFF${(await fs.readFile(target, "utf8")).replace(/^\uFEFF+/, "")}`)
          return true
        })
      return Effect.promise(() =>
        Promise.all([fs.writeFile(preserved, "\uFEFFbefore"), fs.writeFile(deduplicated, "\uFEFFbefore")]),
      ).pipe(
        Effect.andThen(
          withTool(tmp.path, fixture, (registry) =>
            Effect.gen(function* () {
              yield* executeTool(registry, call({ path: "preserved.txt", content: "after" }, "call-preserved"))
              yield* executeTool(
                registry,
                call({ path: "deduplicated.txt", content: "\uFEFFafter" }, "call-deduplicated"),
              )

              expect(yield* Effect.promise(() => fs.readFile(preserved, "utf8"))).toBe("\uFEFFafter")
              expect(yield* Effect.promise(() => fs.readFile(deduplicated, "utf8"))).toBe("\uFEFFafter")
            }),
          ),
        ),
      )
    }),
  )

  it.live("accepts an absolute file path inside the active Location", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      const target = path.join(tmp.path, "absolute.txt")
      return withTool(tmp.path, fixture, (registry) =>
        executeTool(registry, call({ path: target, content: "inside" })),
      ).pipe(
        Effect.andThen((result) =>
          Effect.gen(function* () {
            expect(result).toMatchObject({
              status: "completed",
              content: [{ type: "text", text: "Created file successfully: absolute.txt" }],
            })
            expect(fixture.assertions.map((input) => input.action)).toEqual(["edit"])
            expect(yield* Effect.promise(() => fs.readFile(target, "utf8"))).toBe("inside")
          }),
        ),
      )
    }),
  )

  it.live("writes an external symlink target with only its in-location permission", () =>
    Effect.acquireUseRelease(
      Effect.promise(() => Promise.all([tmpdir(), tmpdir()])),
      ([active, outside]) => {
        const fixture = makeWriteFixture()
        if (process.platform === "win32") return Effect.void
        const target = path.join(outside.path, "external.txt")
        const link = path.join(active.path, "link.txt")
        return Effect.promise(async () => {
          await fs.writeFile(target, "before")
          await fs.symlink(target, link)
        }).pipe(
          Effect.andThen(
            withTool(active.path, fixture, (registry) =>
              executeTool(registry, call({ path: "link.txt", content: "after" })),
            ),
          ),
          Effect.andThen((result) =>
            Effect.sync(() => {
              expect(result.status).toBe("completed")
              expect(fixture.assertions.map((input) => input.action)).toEqual(["edit"])
              expect(fixture.assertions[0]?.resources).toEqual(["link.txt"])
            }),
          ),
          Effect.andThen(Effect.promise(() => fs.readFile(target, "utf8"))),
          Effect.tap((content) => Effect.sync(() => expect(content).toBe("after"))),
        )
      },
      ([active, outside]) =>
        Effect.promise(() =>
          Promise.all([active[Symbol.asyncDispose](), outside[Symbol.asyncDispose]()]).then(() => undefined),
        ),
    ),
  )

  it.live("approves an explicit external absolute path before edit", () =>
    Effect.acquireUseRelease(
      Effect.promise(() => Promise.all([tmpdir(), tmpdir()])),
      ([active, outside]) => {
        const fixture = makeWriteFixture()
        const target = path.join(outside.path, "external.txt")
        return withTool(active.path, fixture, (registry) =>
          executeTool(registry, call({ path: target, content: "external" })),
        ).pipe(
          Effect.andThen((settled) =>
            Effect.gen(function* () {
              const absoluteTarget = target
              expect(fixture.assertions.map((input) => input.action)).toEqual(["external_directory", "edit"])
              expect(fixture.assertions[0]).toMatchObject({
                resources: [path.join(outside.path, "*").replaceAll("\\", "/")],
              })
              expect(fixture.assertions[1]).toMatchObject({
                resources: [absoluteTarget.replaceAll("\\", "/")],
                save: ["*"],
              })
              expect(settled).toMatchObject({
                status: "completed",
                output: `Created file successfully: ${absoluteTarget.replaceAll("\\", "/")}`,
              })
              expect(yield* Effect.promise(() => fs.readFile(target, "utf8"))).toBe("external")
              expect(fixture.writes).toEqual([absoluteTarget])
            }),
          ),
        )
      },
      ([active, outside]) =>
        Effect.promise(() =>
          Promise.all([active[Symbol.asyncDispose](), outside[Symbol.asyncDispose]()]).then(() => undefined),
        ),
    ),
  )

  it.live("saves external directory approval at the nearest project directory", () =>
    Effect.acquireUseRelease(
      Effect.promise(() => Promise.all([tmpdir(), tmpdir()])),
      ([active, outside]) => {
        const fixture = makeWriteFixture()
        const repo = path.join(outside.path, "repo")
        const nested = path.join(repo, "packages", "app")
        const target = path.join(nested, "external.txt")
        return Effect.promise(() =>
          Promise.all([fs.mkdir(path.join(repo, ".git"), { recursive: true }), fs.mkdir(nested, { recursive: true })]),
        ).pipe(
          Effect.andThen(
            withTool(active.path, fixture, (registry) =>
              executeTool(registry, call({ path: target, content: "external" })),
            ),
          ),
          Effect.andThen(
            Effect.gen(function* () {
              expect(fixture.assertions[0]).toMatchObject({
                action: "external_directory",
                resources: [path.join(nested, "*").replaceAll("\\", "/")],
                save: [path.join(repo, "*").replaceAll("\\", "/")],
              })
            }),
          ),
        )
      },
      ([active, outside]) =>
        Effect.promise(() =>
          Promise.all([active[Symbol.asyncDispose](), outside[Symbol.asyncDispose]()]).then(() => undefined),
        ),
    ),
  )

  it.live("does not write when external_directory or edit approval is denied", () =>
    Effect.acquireUseRelease(
      Effect.promise(() => Promise.all([tmpdir(), tmpdir()])),
      ([active, outside]) =>
        Effect.gen(function* () {
          const external = path.join(outside.path, "denied.txt")
          const fixture = makeWriteFixture()
          fixture.denyAction = "external_directory"
          expect(
            yield* withTool(active.path, fixture, (registry) =>
              executeTool(registry, call({ path: external, content: "blocked" })),
            ),
          ).toEqual({
            status: "error",
            error: { type: "permission.rejected", message: "Permission denied: external_directory" },
          })
          expect(fixture.assertions.map((input) => input.action)).toEqual(["external_directory"])
          expect(fixture.writes).toEqual([])

          const deniedEdit = makeWriteFixture()
          deniedEdit.denyAction = "edit"
          expect(
            yield* withTool(active.path, deniedEdit, (registry) =>
              executeTool(registry, call({ path: "denied.txt", content: "blocked" })),
            ),
          ).toEqual({
            status: "error",
            error: { type: "permission.rejected", message: "Permission denied: edit" },
          })
          expect(deniedEdit.assertions.map((input) => input.action)).toEqual(["edit"])
          expect(deniedEdit.writes).toEqual([])
        }),
      ([active, outside]) =>
        Effect.promise(() =>
          Promise.all([active[Symbol.asyncDispose](), outside[Symbol.asyncDispose]()]).then(() => undefined),
        ),
    ),
  )

  it.live("creates a new unformatted file without span failures or post-write reads", () => {
    const spans: Tracer.NativeSpan[] = []
    const tracer = Tracer.make({
      span(options) {
        const span = new Tracer.NativeSpan(options)
        spans.push(span)
        return span
      },
    })
    return withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      return withTool(tmp.path, fixture, (registry) =>
        Effect.gen(function* () {
          const target = path.join(yield* Effect.promise(() => fs.realpath(tmp.path)), "src", "fresh.txt")
          const settled = yield* executeTool(registry, call({ path: "src/fresh.txt", content: "hello" }))
          expect(settled.status).toBe("completed")
          // Only the pre-write diff probe and the 3-byte BOM header check run; the written file is not re-read.
          expect(fixture.reads).toEqual([
            { target, length: undefined },
            { target, length: 3 },
          ])
          const mutationSpans = spans.filter((span) => span.name.startsWith("FileMutation."))
          expect(mutationSpans.some((span) => span.name === "FileMutation.readOptionalText")).toBe(true)
          for (const span of mutationSpans) {
            if (span.status._tag === "Ended") {
              expect(Exit.isFailure(span.status.exit)).toBe(false)
            }
          }
        }),
      ).pipe(Effect.provideService(Tracer.Tracer, tracer))
    })
  })

  it.live("isolates returned metadata from permission hooks that mutate the preview diff", () =>
    withTempDir((tmp) => {
      const fixture = makeWriteFixture()
      fixture.onAssert = (input) => {
        const files = input.metadata?.files as Array<{ patch: string }> | undefined
        if (files?.[0]) files[0].patch = "mutated-by-hook"
      }
      return withTool(tmp.path, fixture, (registry) =>
        executeTool(registry, call({ path: "hook.txt", content: "after" })),
      ).pipe(
        Effect.andThen((settled) =>
          Effect.sync(() => {
            expect(settled).toMatchObject({
              status: "completed",
              metadata: {
                files: [{ file: "hook.txt", status: "added", patch: expect.stringContaining("+after") }],
              },
            })
          }),
        ),
      )
    }),
  )
})
