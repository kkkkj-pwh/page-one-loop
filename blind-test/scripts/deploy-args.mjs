import { readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { gzipSync } from "node:zlib";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = join(__dirname, "..");
const files = ["worker.js"];
const modules = Object.fromEntries(
  files.map((f) => [f, readFileSync(join(root, f), "utf8")])
);

// Gzip+base64 the module so connector CLI argv stays well under its size limit.
const packed = gzipSync(Buffer.from(JSON.stringify(modules), "utf8")).toString("base64");

const code = `async () => {
  const id = "d7b42b96f3e927e662243b0485ab1bad";
  const bin = atob("${packed}");
  const bytes = Uint8Array.from(bin, c => c.charCodeAt(0));
  const stream = new DecompressionStream("gzip");
  const modules = JSON.parse(await new Response(new Blob([bytes]).stream().pipeThrough(stream)).text());
  const metadata = {
    main_module: "worker.js",
    compatibility_date: "2026-12-01",
    bindings: []
  };
  const form = new FormData();
  form.append("metadata", new Blob([JSON.stringify(metadata)], { type: "application/json" }));
  for (const [name, content] of Object.entries(modules)) {
    form.append(name, new Blob([content], { type: "application/javascript+module" }), name);
  }
  const up = await cloudflare.request({ method: "PUT", path: \`/accounts/\${id}/workers/scripts/sentry-blind-test\`, body: form });
  const route = await cloudflare.request({ method: "POST", path: \`/accounts/\${id}/workers/scripts/sentry-blind-test/subdomain\`, body: { enabled: true } }).catch(e => ({ error: String(e).slice(0,300) }));
  return { uploaded: up.success, id: up.result?.id, route: route.result || route };
}`;

writeFileSync("/tmp/blind-deploy-args.json", JSON.stringify({ code }));
console.log("args written", code.length);
