# 0013 — The documentation is a site built from `docs/`, served with the console

**Context.** Users, integrators, developers and operators each need documentation, and the
people who use agents will not read Markdown on a code host. The project already keeps its
documents as Markdown next to the code, with Mermaid diagrams.

**Decision.** `website/` holds a Docusaurus site whose pages are the files in `docs/`,
unchanged. The image build compiles it and the API serves it at `/help`; the console links to
it. The OpenAPI description of the integration API is rendered there as a reference. Pages
stay plain Markdown so they read the same on the code host.

**Alternatives.** (1) Markdown on the code host only: nothing to build, but no navigation,
no search-friendly structure, and not where users are. (2) MkDocs: Python like the rest, no
Node toolchain; chosen against because Docusaurus was asked for and renders the API reference
and Mermaid out of the box. (3) A separate documentation service: its own origin and a
stricter content policy for the console, at the cost of one more process.

**Consequences.** A Node toolchain exists in the build (not at run time: the result is
static files). The image build takes about a minute longer when docs change, and a broken
link between pages fails it. The site shares the console's origin and needs inline scripts,
so `/help` gets its own, looser content policy.

**In production.** Its own host, search, and versions that follow releases.
