--!strict
-- Remotes.lua — the declarative list of every remote in the project (docs/ARCHITECTURE.md).
-- Net.lua is the ONLY place that turns these names into instances; nobody else may
-- Instance.new a remote.
--
-- Adding a remote means adding exactly one string here (and naming it in that sprint's
-- summary). Net.Event / Net.Function error on any name not listed here.

return {
    -- RemoteEvents: server -> client FireClient, client -> server FireServer.
    Event = {},
    -- RemoteFunctions: client -> server InvokeServer only (never InvokeClient).
    Function = {},
}
