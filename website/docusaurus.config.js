// The documentation site. Its pages are the Markdown files in ../docs, unchanged, so the
// same text reads well on GitHub and here. Built into the API image and served at /help.
const REPO = 'https://github.com/Septimus4/agentic-coworkers/blob/main/';

// Docs link to files outside docs/ (the README, source files). On the site those point at
// the repository instead of a page that does not exist.
function linksOutsideDocs() {
  const visit = (node) => {
    if (node.type === 'link' && node.url.startsWith('../')) {
      node.url = REPO + node.url.replace(/^(\.\.\/)+/, '');
    }
    (node.children || []).forEach(visit);
  };
  return visit;
}

/** @type {import('@docusaurus/types').Config} */
module.exports = {
  title: 'Agentic coworkers',
  tagline: 'AI coworkers for every team at Foo, in Mattermost',
  url: 'http://localhost:8000',
  baseUrl: '/help/',
  onBrokenLinks: 'throw',
  // Plain Markdown, not MDX: the docs use < and { freely.
  markdown: {format: 'detect', mermaid: true, hooks: {onBrokenMarkdownLinks: 'throw'}},
  themes: ['@docusaurus/theme-mermaid'],
  presets: [
    [
      'classic',
      {
        docs: {
          path: '../docs',
          routeBasePath: '/',
          sidebarPath: './sidebars.js',
          beforeDefaultRemarkPlugins: [linksOutsideDocs],
        },
        blog: false,
        theme: {customCss: './src/css/custom.css'},
      },
    ],
    [
      'redocusaurus',
      {specs: [{id: 'api', spec: '../docs/openapi.json', route: '/api-reference/'}]},
    ],
  ],
  themeConfig: {
    navbar: {
      title: 'Agentic coworkers',
      items: [
        {to: '/USER_GUIDE', label: 'Use', position: 'left'},
        {to: '/API', label: 'Integrate', position: 'left'},
        {to: '/DEVELOPMENT', label: 'Build', position: 'left'},
        {to: '/OPERATIONS', label: 'Run', position: 'left'},
        {to: '/api-reference/', label: 'API reference', position: 'left'},
        {href: 'http://localhost:8000/', label: 'Console', position: 'right'},
      ],
    },
    colorMode: {respectPrefersColorScheme: true},
  },
};
