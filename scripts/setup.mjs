#!/usr/bin/env node
// =============================================================================
// Trading Journal — Sierra Chart Provider Setup & Seamless Upgrade Wizard
// -----------------------------------------------------------------------------
// Zero dependencies (Node 20+). Syncs configuration with `../trading-journal/.env`
// so upgrading an existing Windows installation preserves every setting and works
// out of the box with zero data loss:
//
//   Interactive wizard:
//     node scripts/setup.mjs
//
//   One-shot automatic migration from ../trading-journal/.env:
//     node scripts/setup.mjs --migrate
// =============================================================================

import { execFileSync } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { copyFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, posix, resolve } from 'node:path';
import { createInterface, emitKeypressEvents } from 'node:readline';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const ENV_PATH = join(ROOT, '.env');
const ENV_BAK = join(ROOT, '.env.bak');
const ENV_EXAMPLE = join(ROOT, '.env.example');

// --- CLI flags --------------------------------------------------------------

const argv = process.argv.slice(2);
const AUTO_MIGRATE = argv.includes('--migrate') || argv.includes('--yes') || argv.includes('-y');
const coreDirIdx = argv.indexOf('--core-dir');
const CORE_ROOT =
  coreDirIdx >= 0 && argv[coreDirIdx + 1]
    ? resolve(process.cwd(), argv[coreDirIdx + 1])
    : resolve(ROOT, '..', 'trading-journal');
const CORE_ENV_PATH = join(CORE_ROOT, '.env');
const CORE_ENV_BAK = join(CORE_ROOT, '.env.bak');
const CORE_ENV_EXAMPLE = join(CORE_ROOT, '.env.example');
const CORE_COMPOSE = join(CORE_ROOT, 'docker-compose.yml');

// --- ANSI helpers -----------------------------------------------------------

const COLOR = process.stdout.isTTY && !process.env.NO_COLOR;
const sgr = (n) => (COLOR ? `\x1b[${n}m` : '');
const RESET = sgr(0);
const BOLD = sgr(1);
const DIM = sgr(2);
const RED = sgr(31);
const GREEN = sgr(32);
const YELLOW = sgr(33);
const CYAN = sgr(36);
const c = (col, s) => `${col}${s}${RESET}`;
const out = (s = '') => process.stdout.write(`${s}\n`);
const note = (s) => out(`   ${DIM}${s}${RESET}`);
const ok = (s) => out(`   ${c(GREEN, '✓')} ${s}`);
const warn = (s) => out(`   ${c(YELLOW, '⚠')} ${s}`);

function banner() {
  out();
  out(`${BOLD}${CYAN}┌────────────────────────────────────────────────────────┐${RESET}`);
  out(`${BOLD}${CYAN}│${RESET}  ${BOLD}Trading Journal — Sierra Chart Provider Setup${RESET}         ${BOLD}${CYAN}│${RESET}`);
  out(`${BOLD}${CYAN}│${RESET}  ${DIM}Configures .scid bars + live TradeActivityLogs tailer${RESET} ${BOLD}${CYAN}│${RESET}`);
  out(`${BOLD}${CYAN}└────────────────────────────────────────────────────────┘${RESET}`);
  out();
}

function section(title) {
  out();
  out(`${BOLD}▌ ${title}${RESET}`);
}

// --- .env parsing & patching ------------------------------------------------

const normalizePath = (s) => s.trim().replace(/^["']|["']$/g, '').replace(/\\/g, '/').replace(/\/+$/, '');

function getEnvKey(content, key) {
  const m = content.match(new RegExp(`^${key}=(.*)$`, 'm'));
  if (!m) return '';
  return m[1].trim().replace(/^["']|["']$/g, '');
}

function setEnvKey(content, key, value, { quote = true } = {}) {
  const line = quote ? `${key}="${value}"` : `${key}=${value}`;
  const active = new RegExp(`^${key}=.*$`, 'm');
  if (active.test(content)) return content.replace(active, line);
  const commented = new RegExp(`^#\\s*${key}=.*$`, 'm');
  if (commented.test(content)) return content.replace(commented, line);
  return `${content.replace(/\n*$/, '\n')}${line}\n`;
}

// --- Optional pre-migration DB rescue (if old Core db container is running) --

function tryRescueLegacyDbSettings() {
  const rescued = {
    dataSymbolMap: '',
    contractPins: '',
    marketDataSource: '',
  };
  if (!existsSync(CORE_COMPOSE)) return rescued;

  const runPsql = (sql) => {
    try {
      return execFileSync(
        'docker',
        [
          'compose',
          '-f',
          CORE_COMPOSE,
          'exec',
          '-T',
          'db',
          'psql',
          '-U',
          'journal',
          '-d',
          'trading_journal',
          '-Atc',
          sql,
        ],
        { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'], timeout: 3000 },
      ).trim();
    } catch {
      return '';
    }
  };

  const mapRows = runPsql('SELECT "tradeRoot" || \'=\' || "dataRoot" FROM "scid_data_symbol_map" ORDER BY "tradeRoot";');
  if (mapRows) {
    rescued.dataSymbolMap = mapRows.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).join(',');
  }

  const pinRows = runPsql(
    'SELECT "canonicalSymbol" || \'=\' || "scidFilename" || \':\' || "priceScale" FROM "scid_contract_map" WHERE "pinned" = true ORDER BY "canonicalSymbol";',
  );
  if (pinRows) {
    rescued.contractPins = pinRows.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).join(',');
  }

  const srcRow = runPsql('SELECT "value" FROM "app_setting" WHERE "key" = \'marketDataSource\';');
  if (srcRow) {
    rescued.marketDataSource = srcRow.replace(/^["']|["']$/g, '').trim().toLowerCase();
  }

  return rescued;
}

// --- Interactive prompts ----------------------------------------------------

function ask(label, { def = '', hint } = {}) {
  return new Promise((res) => {
    const rl = createInterface({ input: process.stdin, output: process.stdout, terminal: true });
    const h = hint ? ` ${DIM}(${hint})${RESET}` : '';
    const d = def ? ` ${DIM}[${def}]${RESET}` : '';
    rl.question(`${c(CYAN, '?')} ${label}${h}${d} `, (raw) => {
      rl.close();
      res(raw.trim() || def);
    });
  });
}

function confirm(label, def = true) {
  return new Promise((res) => {
    const rl = createInterface({ input: process.stdin, output: process.stdout, terminal: true });
    const hint = def ? '[Y/n]' : '[y/N]';
    rl.question(`${c(CYAN, '?')} ${label} ${DIM}${hint}${RESET} `, (raw) => {
      rl.close();
      const v = raw.trim().toLowerCase();
      res(v ? v === 'y' || v === 'yes' : def);
    });
  });
}

function select(title, options) {
  return new Promise((res) => {
    const stdin = process.stdin;
    let idx = Math.max(0, options.findIndex((o) => o.default));
    let drawn = 0;

    const lines = () => {
      const rows = [`${c(CYAN, '?')} ${BOLD}${title}${RESET}`];
      options.forEach((o, i) => {
        const on = i === idx;
        const pointer = on ? c(CYAN, '❯') : ' ';
        const num = c(DIM, `${i + 1}.`);
        const label = on ? `${BOLD}${CYAN}${o.label}${RESET}` : o.label;
        const desc = o.description ? c(DIM, ` — ${o.description}`) : '';
        rows.push(`  ${pointer} ${num} ${label}${desc}`);
      });
      rows.push(c(DIM, '  ↑/↓ move · number jump · Enter select'));
      return rows;
    };

    const draw = (first) => {
      if (!first) process.stdout.write(`\x1b[${drawn}A`);
      process.stdout.write('\x1b[0J');
      const rows = lines();
      drawn = rows.length;
      process.stdout.write(`${rows.join('\n')}\n`);
    };

    const cleanup = () => {
      stdin.setRawMode(false);
      stdin.removeListener('keypress', onKey);
      stdin.pause();
    };

    const onKey = (str, key) => {
      if (!key) return;
      if (key.ctrl && key.name === 'c') {
        cleanup();
        out();
        process.exit(130);
      }
      if (key.name === 'up' || key.name === 'k') idx = (idx - 1 + options.length) % options.length;
      else if (key.name === 'down' || key.name === 'j') idx = (idx + 1) % options.length;
      else if (/^[1-9]$/.test(str || '')) {
        const n = Number(str) - 1;
        if (n < options.length) idx = n;
      } else if (key.name === 'return' || key.name === 'enter') {
        cleanup();
        return res(options[idx]);
      } else return;
      draw(false);
    };

    emitKeypressEvents(stdin);
    stdin.setRawMode(true);
    stdin.resume();
    draw(true);
    stdin.on('keypress', onKey);
  });
}

// --- Main -------------------------------------------------------------------

async function main() {
  if (!existsSync(ENV_EXAMPLE)) {
    out(`${RED}Missing .env.example at ${ENV_EXAMPLE}${RESET}`);
    process.exit(1);
  }
  if (!AUTO_MIGRATE && (!process.stdin.isTTY || !process.stdout.isTTY)) {
    out(`${RED}Interactive mode requires a TTY. For non-interactive migration run:${RESET}`);
    out(`  ${BOLD}node scripts/setup.mjs --migrate${RESET}`);
    process.exit(1);
  }

  banner();

  const hadPrivateEnv = existsSync(ENV_PATH);
  let privContent = readFileSync(hadPrivateEnv ? ENV_PATH : ENV_EXAMPLE, 'utf8');

  const hasCoreRepo = existsSync(CORE_ENV_PATH) || existsSync(CORE_ENV_EXAMPLE);
  const hadCoreEnv = existsSync(CORE_ENV_PATH);
  let coreContent = hadCoreEnv
    ? readFileSync(CORE_ENV_PATH, 'utf8')
    : existsSync(CORE_ENV_EXAMPLE)
      ? readFileSync(CORE_ENV_EXAMPLE, 'utf8')
      : '';

  if (hadCoreEnv) {
    ok(`Detected Core configuration at ${CORE_ENV_PATH}`);
  } else if (hasCoreRepo) {
    warn(`No .env found in ${CORE_ROOT} yet — will initialize from .env.example if synced.`);
  } else {
    warn(`Sibling Core repo not found at ${CORE_ROOT} (pass --core-dir <path> if elsewhere).`);
  }

  // Best-effort rescue of pinned SCID maps / marketDataSource from running Postgres container.
  const rescued = tryRescueLegacyDbSettings();
  if (rescued.dataSymbolMap) ok(`Rescued custom SCID symbol map from DB: ${rescued.dataSymbolMap}`);
  if (rescued.contractPins) ok(`Rescued pinned SCID contracts from DB: ${rescued.contractPins}`);

  // Seed defaults from existing private .env first, then Core .env.
  let dataDir = normalizePath(
    getEnvKey(privContent, 'SIERRACHART_HOST_DATA_DIR') ||
      getEnvKey(coreContent, 'SIERRACHART_HOST_DATA_DIR') ||
      getEnvKey(coreContent, 'SIERRACHART_DATA_DIR') ||
      'C:/SierraChart/Data',
  );

  const inferredTalDir = dataDir ? `${posix.dirname(dataDir)}/TradeActivityLogs` : 'C:/SierraChart/TradeActivityLogs';
  let talDir = normalizePath(
    getEnvKey(privContent, 'SIERRACHART_HOST_TRADE_ACTIVITY_DIR') ||
      getEnvKey(coreContent, 'SIERRACHART_HOST_TRADE_ACTIVITY_DIR') ||
      getEnvKey(coreContent, 'SIERRACHART_TRADE_ACTIVITY_DIR') ||
      inferredTalDir,
  );

  const pollMs =
    getEnvKey(privContent, 'LIVE_INGEST_POLL_MS') ||
    getEnvKey(coreContent, 'LIVE_INGEST_POLL_MS') ||
    '1500';

  const databentoKey = getEnvKey(coreContent, 'DATABENTO_API_KEY');
  let defaultScope = getEnvKey(privContent, 'SCID_SCOPE');
  if (!defaultScope) {
    if (rescued.marketDataSource === 'sierrachart') {
      defaultScope = 'all';
    } else if (databentoKey) {
      defaultScope = 'hybrid';
    } else {
      defaultScope = 'all';
    }
  }

  let scope = defaultScope;
  if (!AUTO_MIGRATE) {
    section('Sierra Chart folders');
    note('Mounted read-only (:ro) into Docker. Forward slashes work on Windows (e.g. C:/SierraChart/Data).');
    dataDir = normalizePath(
      await ask('Sierra Chart Data folder (.scid files)', {
        def: dataDir,
      }),
    );
    const nextDefaultTal =
      talDir && talDir !== 'C:/SierraChart/TradeActivityLogs'
        ? talDir
        : `${posix.dirname(dataDir)}/TradeActivityLogs`;
    talDir = normalizePath(
      await ask('Sierra Chart TradeActivityLogs folder (.data fill logs)', {
        def: nextDefaultTal,
      }),
    );

    section('Market-data mode');
    const scopeChoice = await select('How should Sierra Chart .scid 1-second bars be used?', [
      {
        value: 'hybrid',
        label: 'Hybrid with Databento Historical (Recommended when DATABENTO_API_KEY is set)',
        description:
          'instant 1s .scid bars today & intraday, auto-upgraded to settled Databento 1s bars',
        default: defaultScope === 'hybrid',
      },
      {
        value: 'all',
        label: 'Sierra Chart .scid for ALL sessions (No Databento needed)',
        description: 'serves both live today and all historical sessions directly from local .scid files',
        default: defaultScope === 'all',
      },
      {
        value: 'today',
        label: 'Same-day only',
        description: 'only serves today; all prior days left to another provider',
        default: defaultScope === 'today',
      },
    ]);
    scope = scopeChoice.value;
  }

  // Shared 256-bit INGEST_API_KEY across Core and Private repos.
  const existingCoreKey =
    getEnvKey(coreContent, 'INGEST_API_KEY') || getEnvKey(coreContent, 'LIVE_INGEST_API_KEY');
  const existingPrivKey = getEnvKey(privContent, 'INGEST_API_KEY');
  let sharedKey = '';
  if (existingCoreKey.length >= 32) {
    sharedKey = existingCoreKey;
  } else if (existingPrivKey.length >= 32) {
    sharedKey = existingPrivKey;
  } else {
    sharedKey = randomBytes(32).toString('hex');
  }

  const dataSymbolMap =
    getEnvKey(privContent, 'SCID_DATA_SYMBOL_MAP') || rescued.dataSymbolMap || '';
  const contractPins =
    getEnvKey(privContent, 'SCID_CONTRACT_PINS') || rescued.contractPins || '';

  // Apply to private .env
  const privUpdates = {
    INGEST_API_KEY: sharedKey,
    SIERRACHART_HOST_DATA_DIR: dataDir,
    SIERRACHART_HOST_TRADE_ACTIVITY_DIR: talDir,
    SIERRACHART_DATA_DIR: dataDir,
    SIERRACHART_TRADE_ACTIVITY_DIR: talDir,
    SCID_SCOPE: scope,
    LIVE_INGEST_POLL_MS: pollMs,
  };
  if (dataSymbolMap) privUpdates.SCID_DATA_SYMBOL_MAP = dataSymbolMap;
  if (contractPins) privUpdates.SCID_CONTRACT_PINS = contractPins;

  for (const [k, v] of Object.entries(privUpdates)) {
    privContent = setEnvKey(privContent, k, v);
  }

  // Prepare Core .env updates if Core repo exists
  let shouldWriteCore = hasCoreRepo;
  if (hasCoreRepo) {
    // 1. Strip obsolete COMPOSE_FILE=...docker-compose.sierrachart.yml overlay line!
    coreContent = coreContent.replace(
      /^COMPOSE_FILE=.*docker-compose\.sierrachart\.yml.*$/gm,
      '# (migrated) SierraChart now runs from trading-journal-private',
    );
    // 2. Sync shared INGEST_API_KEY and loopback-only BIND_HOST.
    coreContent = setEnvKey(coreContent, 'INGEST_API_KEY', sharedKey);
    coreContent = setEnvKey(coreContent, 'BIND_HOST', '127.0.0.1');

    // 3. Configure COMPOSE_PROFILES cleanly so Databento runs in Core iff hybrid/today + key present.
    const existingProfiles = getEnvKey(coreContent, 'COMPOSE_PROFILES')
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    const nonMdProfiles = existingProfiles.filter((p) => !p.startsWith('md-'));
    if (scope !== 'all' && databentoKey) {
      if (!existingProfiles.some((p) => p === 'md-databento-delayed' || p === 'md-databento-live')) {
        nonMdProfiles.unshift('md-databento-delayed');
      } else {
        for (const p of existingProfiles) {
          if (p.startsWith('md-') && !nonMdProfiles.includes(p)) nonMdProfiles.unshift(p);
        }
      }
      coreContent = setEnvKey(coreContent, 'COMPOSE_PROFILES', nonMdProfiles.join(','));
    } else if (scope === 'all') {
      coreContent = setEnvKey(coreContent, 'COMPOSE_PROFILES', nonMdProfiles.join(','));
    }
  }

  section('Summary');
  out(`   SCID Data dir         ${BOLD}${dataDir}${RESET}`);
  out(`   TradeActivityLogs     ${BOLD}${talDir}${RESET}`);
  out(`   SCID scope            ${c(CYAN, scope)}${scope === 'hybrid' && databentoKey ? c(DIM, ' (paired with Core md-databento-delayed)') : ''}`);
  out(`   Micro->Parent map     ${c(GREEN, 'auto (MNQ->NQ, MES->ES, M2K->RTY, MYM->YM, ...)')}${dataSymbolMap ? ` + ${dataSymbolMap}` : ''}`);
  out(`   Shared INGEST_API_KEY ${c(GREEN, 'synced (256-bit)')}`);
  if (hasCoreRepo) {
    out(`   Core .env synced      ${BOLD}${CORE_ENV_PATH}${RESET} ${DIM}(backed up to .env.bak)${RESET}`);
  }
  out();

  if (!AUTO_MIGRATE) {
    if (!(await confirm('Write configuration files now?', true))) {
      out(`${YELLOW}Aborted — no files changed.${RESET}`);
      process.exit(0);
    }
  }

  if (hadPrivateEnv) {
    copyFileSync(ENV_PATH, ENV_BAK);
    note(`Backed up previous ${ENV_PATH} -> .env.bak`);
  }
  writeFileSync(ENV_PATH, privContent);
  ok(`Wrote ${ENV_PATH}`);

  if (shouldWriteCore) {
    if (hadCoreEnv) {
      copyFileSync(CORE_ENV_PATH, CORE_ENV_BAK);
      note(`Backed up previous ${CORE_ENV_PATH} -> .env.bak`);
    }
    writeFileSync(CORE_ENV_PATH, coreContent);
    ok(`Updated ${CORE_ENV_PATH} (preserved all existing keys, removed legacy COMPOSE_FILE, synced INGEST_API_KEY)`);
  }

  out();
  out(`${BOLD}${GREEN}Ready!${RESET} Bring up Core first, then this Sierra Chart provider stack:`);
  out(`   1. ${BOLD}cd "${CORE_ROOT}" && docker compose up -d --build --remove-orphans${RESET}`);
  out(`   2. ${BOLD}cd "${ROOT}" && docker compose up -d --build${RESET}`);
  out();
}

main().catch((err) => {
  out(`\n${RED}Setup failed: ${err?.message || err}${RESET}`);
  process.exit(1);
});
