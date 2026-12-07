import { defineConfig } from 'vitepress';

export default defineConfig({
  title: 'allowances',
  description:
    'Python grants and consumable budgets, checked before an operation and recorded in an append-only ledger, ' +
    'and an alternative permissions implementation. Async-first and storage-agnostic, with Django and adorm backends.',
  lastUpdated: true,

  transformHead({ pageData, siteConfig }) {
    const path = pageData.relativePath.replace(/(^|\/)index\.md$/, '$1').replace(/\.md$/, '.html');
    return [['link', { rel: 'canonical', href: `https://docs.velis.si${siteConfig.site.base}${path}` }]];
  },

  themeConfig: {
    nav: [
      { text: 'Guide', link: '/guide/', activeMatch: '/guide/' },
      { text: 'Backends', link: '/backends/', activeMatch: '/backends/' },
      { text: 'API', link: '/api/core', activeMatch: '/api/' },
    ],

    sidebar: {
      '/guide/': [
        {
          text: 'Introduction',
          items: [
            { text: 'What it is', link: '/guide/' },
            { text: 'Getting started', link: '/guide/getting-started' },
            { text: 'Concepts', link: '/guide/concepts' },
            { text: 'Scope and design', link: '/guide/design' },
          ],
        },
        {
          text: 'Using it',
          items: [
            { text: 'Fulfilment order', link: '/guide/fulfillment-order' },
            { text: 'Sliding windows', link: '/guide/sliding-windows' },
            { text: 'Overdraft', link: '/guide/overdraft' },
            { text: 'Reversals and recovery', link: '/guide/reversals' },
            { text: 'Plans and archival', link: '/guide/plans-and-archival' },
            { text: 'Credits and budgets', link: '/guide/credits-and-budgets' },
            { text: 'Rights and permissions', link: '/guide/permissions' },
            { text: 'Permissions quick start', link: '/guide/permissions-quick-start' },
            { text: 'Merging duplicate subjects', link: '/guide/merging-subjects' },
            { text: 'Synchronous API', link: '/guide/synchronous' },
          ],
        },
        {
          text: 'Upgrading',
          items: [{ text: 'Upgrading to 0.4', link: '/guide/upgrading' }],
        },
      ],
      '/backends/': [
        {
          text: 'Backends',
          items: [
            { text: 'How the port works', link: '/backends/' },
            { text: 'Django', link: '/backends/django' },
            { text: 'adorm', link: '/backends/adorm' },
            { text: 'In-memory', link: '/backends/memory' },
            { text: 'Writing a backend', link: '/backends/writing-a-backend' },
            { text: 'Redis as a backend', link: '/backends/redis' },
          ],
        },
      ],
      '/api/': [
        {
          text: 'API',
          items: [
            { text: 'Core', link: '/api/core' },
            { text: 'Django adapter', link: '/api/django' },
          ],
        },
      ],
    },

    outline: [2, 3],

    search: { provider: 'local' },

    socialLinks: [],

    footer: {
      message: 'MIT licensed.',
    },
  },
});
