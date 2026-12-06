import { connection } from "next/server";
import VoiceGuide from "@/components/VoiceGuide";
import { gateConfig, publicConfig } from "@/lib/gate";

export default async function Page() {
  await connection();   // read the environment per request, not at build time
  // Only whether a code is needed and the public Turnstile site key reach the browser.
  const { needsCode, turnstileSiteKey } = publicConfig(gateConfig(process.env));
  return <VoiceGuide needsCode={needsCode} turnstileSiteKey={turnstileSiteKey} />;
}
