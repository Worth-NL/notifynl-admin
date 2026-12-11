import { readFileSync, existsSync, readdirSync } from 'node:fs';
import { nodeResolve } from '@rollup/plugin-node-resolve';
import commonjs from '@rollup/plugin-commonjs';
import terser from '@rollup/plugin-terser';
import { copy } from '@web/rollup-plugin-copy';
import styles from "rollup-plugin-styler";
import postCSSReplace from 'postcss-replace';

const paths = {
  src: 'app/assets/',
  dist: 'app/static/',
  npm: 'node_modules/',
  govuk_frontend: 'node_modules/govuk-frontend/dist/'
};

// this repo uses .env rather than environment.sh; whichever entry point invokes rollup
// (VS Code, make, or a raw `npm run build`/`npm run watch`), fall back to reading it directly
// so /static/ prefixes in built CSS aren't stripped as if for a production CDN build
if (!process.env.NOTIFY_ENVIRONMENT && existsSync('.env')) {
  const match = readFileSync('.env', 'utf8').match(/^NOTIFY_ENVIRONMENT=(.*)$/m);
  if (match) process.env.NOTIFY_ENVIRONMENT = match[1].trim();
}

// [NOTIFYNL] the Dutch error pages, written where upstream copies its own
const copyErrorPagesNl = {
  name: 'copy-error-pages-nl',
  generateBundle() {
    for (const name of readdirSync(`${paths.src}error_pages_nl`)) {
      this.emitFile({
        type: 'asset',
        fileName: `error_pages/${name}`,
        source: readFileSync(`${paths.src}error_pages_nl/${name}`)
      });
    }
  }
};

const isDevelopment = Boolean(process.env.NOTIFY_ENVIRONMENT === 'development')

export default [
  // ESM compilation and copy static assets
  {
    input: paths.src + 'javascripts/esm/all-esm.mjs',
    output: {
      dir: paths.dist,
      entryFileNames: 'javascripts/all-esm.mjs',
      format: 'es',
      sourcemap: true
    },
    plugins: [
      commonjs(),
      nodeResolve(),
      terser(),
      // copy images and error pages
      copy({
        rootDir: paths.src,
        patterns: ['images/**/*']
      }),
      copyErrorPagesNl,
      // govuk-frontend static assets
      copy({
        rootDir: `${paths.govuk_frontend}govuk/assets/`,
        patterns: ['images/**/*', 'fonts/**/*', 'manifest.json'],
        // [NOTIFYNL] NL images replace govuk-frontend's of the same name
        exclude: readdirSync(`${paths.src}images`).map(name => `images/${name}`)
      })
    ]
  },
  // SCSS compilation
  {
    input: [
      paths.src + 'stylesheets/main.scss',
      paths.src + 'stylesheets/print.scss'
    ],
    output: {
      dir: paths.dist + 'stylesheets/',
      assetFileNames: "[name][extname]",
    },
    plugins: [
      // https://anidetrix.github.io/rollup-plugin-styles/interfaces/types.Options.html
      styles({
        mode: "extract",
        sass: {
          includePaths: [
            paths.govuk_frontend,
            paths.npm
          ],
          silenceDeprecations: [
            "global-builtin",
            "color-functions",
            "slash-div",
            "import"
          ]
        },
        minimize: true,
        url: false,
        sourceMap: true,
        plugins:[
          // Rewrite /static prefix for URLs in CSS files for production
          !isDevelopment && postCSSReplace({
            pattern: /\/static\//g,
            data: {
              replaceAll: '/'
            }
          }),
        ]
      }),
    ]
  }
];
