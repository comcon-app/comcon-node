// Signs in through the Comcon panel inside ComfyUI, the way a user does, in Safari's engine.
import { webkit } from 'playwright';
const browser = await webkit.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
const errors = [];
page.on('pageerror', (e) => errors.push(e.message));
const shot = async (name) => { await page.screenshot({ path: `shots/${name}.jpg`, type: 'jpeg', quality: 45 }); };
let ok = false;
try {
  await page.goto('http://127.0.0.1:8188/', { waitUntil: 'load' });
  const btn = page.locator('#cc-btn');
  await btn.waitFor({ timeout: 60000 });
  await shot('1-comfyui');
  for (let i = 0; i < 3; i++) await page.keyboard.press('Escape');
  await btn.click();
  await page.getByRole('button', { name: 'I already have an account' }).click({ timeout: 30000 });
  await page.locator('.cc-auth-input[type=email]').fill('mac@test.invalid');
  await page.locator('.cc-auth-input[type=password]').first().fill('not-a-real-password');
  await shot('2-signin');
  await page.locator('button.cc-auth-btn').click();
  await page.waitForTimeout(8000);
  await shot('3-after-signin');
  const link = page.getByRole('button', { name: /Link and open/i });
  console.log('link button shown:', await link.count());
  const status = await page.evaluate(async () => (await fetch('/comcon/status')).json());
  console.log('status:', JSON.stringify(status, (k, v) => (/token|url|email/i.test(k) ? undefined : v)));
  ok = true;
} catch (e) {
  console.log('SIGN-IN FAILED:', e.message.split('\n')[0]);
  await shot('9-failed');
}
console.log('page errors:', JSON.stringify(errors.slice(0, 10)));
await browser.close();
process.exit(ok ? 0 : 1);
