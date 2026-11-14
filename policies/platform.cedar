// Platform policies: the floor and the ceilings. Written by platform admins and source owners.
// `forbid` always wins over `permit`, so nothing a team writes can lift these.

// Floor: nothing is processed in a restricted venue (payroll, HR cases, security, exec).
@id("platform.floor.restricted-venue")
forbid (principal, action, resource)
when { context.venue_restricted };

// Floor: restricted data never reaches an agent.
@id("platform.floor.restricted-data")
forbid (principal, action, resource)
when { context.data_class == "restricted" };

// Floor: a suspended or unpublished agent can do nothing.
@id("platform.floor.agent-not-active")
forbid (principal, action, resource)
unless { context.agent_active };

// Floor: an agent only uses a source it holds a live grant for.
@id("platform.floor.no-grant")
forbid (principal, action, resource)
unless { context.grant_active };

// Ceiling "deny": destructive actions are never available to agents.
@id("platform.ceiling.no-delete")
forbid (principal, action in [Action::"tickets.delete", Action::"code.delete_branch"], resource);

// Ceiling "ask": these need a fresh human decision every time. A standing grant is not
// enough, whatever a team permits.
@id("platform.ceiling.ask.close-ticket")
forbid (principal, action == Action::"tickets.close", resource)
unless { context.approved_now };

// Default: reading is allowed wherever the agent has a grant.
@id("platform.default.read")
permit (principal, action in [Action::"wiki.search", Action::"wiki.read",
                              Action::"tickets.search", Action::"tickets.read",
                              Action::"code.search", Action::"code.read", Action::"code.owners"],
        resource);

// Default: writing is possible once a human approves.
@id("platform.default.write-needs-approval")
permit (principal, action in [Action::"tickets.create", Action::"tickets.comment",
                              Action::"tickets.close"],
        resource)
when { context.approved };
