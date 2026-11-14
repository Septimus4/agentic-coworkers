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

// Ceiling "ask": creating a ticket puts a person's name on something new, so that person
// agrees to it, case by case or with their own standing approval. A team cannot waive this
// for its members.
@id("platform.ceiling.ask.create-ticket")
forbid (principal, action == Action::"tickets.create", resource)
unless { context.approved };

// Ceiling "ask": these need a fresh human decision every time. A standing grant is not
// enough, whatever a team permits.
@id("platform.ceiling.ask.close-ticket")
forbid (principal, action == Action::"tickets.close", resource)
unless { context.approved_now };

// --- The mesh: one agent consulting another ------------------------------------------------
// The consulted agent runs for the same person, with its own team's sources and rules. It can
// therefore tell the asker nothing they could not have got by asking it directly.

// A consulted agent answers; it does not act. Whoever wants a change asks that agent
// themselves, so every write has one agent and one person behind it.
@id("platform.mesh.consulted-agents-read-only")
forbid (principal, action, resource)
when { context.delegated && context.writes };

// Chains stay short and cannot loop.
@id("platform.mesh.depth")
forbid (principal, action == Action::"agents.ask", resource)
when { context.delegation_depth >= 2 };

@id("platform.mesh.no-cycle")
forbid (principal, action == Action::"agents.ask", resource)
when { context.delegation_cycle };

// One request may fan out to a bounded number of consultations in total.
@id("platform.mesh.budget")
forbid (principal, action == Action::"agents.ask", resource)
when { context.delegations_used >= 4 };

@id("platform.mesh.callee-not-live")
forbid (principal, action == Action::"agents.ask", resource)
unless { context.callee_active };

// Default: any live agent may consult any other live agent.
@id("platform.default.ask-agent")
permit (principal, action == Action::"agents.ask", resource);

// And may search the directory of live agents, which every employee can open in the console.
@id("platform.default.find-agent")
permit (principal, action == Action::"agents.find", resource);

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
