// Короткий замер обработки поручений на локальном стенде. Все клиенты и поручения синтетические.
const port = Number(process.env.E2E_PORT ?? 8080);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("E2E_PORT должен быть номером порта");
const url = `http://127.0.0.1:${port}/api/tasks`;
const body = JSON.stringify({ text: "Найди SSD Samsung 2 ТБ с гарантией" });
const count = 60;

async function task() {
  const started = performance.now();
  const response = await fetch(url, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body,
    redirect: "error",
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) throw new Error(`Поручение: HTTP ${response.status}`);
  const result = await response.json();
  if (result.parser !== "rules" || !result.recommended_offer_id) {
    throw new Error("Для замера нужен стенд с разбором правилами и рабочими тестовыми каталогами");
  }
  return performance.now() - started;
}

function percentile(sorted, value) {
  return sorted[Math.ceil(sorted.length * value) - 1].toFixed(1);
}

for (let i = 0; i < 5; i++) await task();
console.log("| Параллельных клиентов | Поручений | Поручений/с | p50, мс | p95, мс |");
console.log("|---:|---:|---:|---:|---:|");
for (const concurrency of [1, 4, 16]) {
  const times = [];
  const started = performance.now();
  await Promise.all(Array.from({ length: concurrency }, async (_, worker) => {
    for (let i = worker; i < count; i += concurrency) times.push(await task());
  }));
  const rps = (count * 1000 / (performance.now() - started)).toFixed(1);
  times.sort((a, b) => a - b);
  console.log(`| ${concurrency} | ${count} | ${rps} | ${percentile(times, 0.50)} | ${percentile(times, 0.95)} |`);
}
