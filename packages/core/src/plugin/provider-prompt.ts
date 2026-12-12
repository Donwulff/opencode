export * as ProviderPromptPlugin from "./provider-prompt.js"

import { define } from "@opencode/plugin/effect/plugin"
import type { SessionHooks } from "@opencode/plugin/effect/session"
import { Effect } from "effect"
import { Config } from "../config.js"
import { SessionSystemPrompt } from "../session/system-prompt.js"

// Apply once after model-specific templates, before identity and other prompt additions.
export const Plugin = define({
  id: "opencode.prompt.provider",
  effect: Effect.fn("ProviderPromptPlugin")(function* (ctx) {
    const config = yield* Config.Service
    const hook = (event: SessionHooks["context"]) =>
      Effect.gen(function* () {
        const system = event.system[0]
        if (!system) return
        const template = Config.latest(yield* config.entries(), "providers")?.[event.model.providerID]?.system_prompt
        if (!template || (yield* ctx.agent.get({ agentID: event.agent })).data.system) return
        event.system[0] = { ...system, text: SessionSystemPrompt.render(template, Object.keys(event.tools)) }
      }).pipe(Effect.catch(() => Effect.void))
    yield* ctx.session.hook("context", hook)
    yield* ctx.session.hook("compaction", hook)
    yield* ctx.session.hook("generate", hook)
  }),
})
