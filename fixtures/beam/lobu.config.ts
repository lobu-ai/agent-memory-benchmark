import { defineConfig } from "@lobu/cli/config";

// A disposable, empty install for the BEAM benchmark. Conversations are written
// as agent-scoped memory through the public save_memory tool; nothing else is
// configured, so retrieval is Lobu's default search over raw turns.
export default defineConfig({
  org: "beam-benchmark",
  orgName: "BEAM benchmark (disposable)",
  agents: [],
});
