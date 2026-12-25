/**
 * TC0: whether a streaming answer can be stopped from the chat (the Stop button
 * and the "Stopped" label). Off unless `NEXT_PUBLIC_CHAT_STOP_ENABLED=true`.
 * Next inlines the value at build time, so a change needs a new build.
 */
export const CHAT_STOP_ENABLED =
  process.env.NEXT_PUBLIC_CHAT_STOP_ENABLED === "true";
