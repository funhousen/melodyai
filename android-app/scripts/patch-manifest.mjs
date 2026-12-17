// Adds the permissions the web app needs (microphone for recording, camera for the selfie check) to the generated manifest.
import { readFileSync, writeFileSync } from "node:fs";

const path = "android/app/src/main/AndroidManifest.xml";
let xml = readFileSync(path, "utf8");
const lines = [
  '<uses-permission android:name="android.permission.RECORD_AUDIO" />',
  '<uses-permission android:name="android.permission.MODIFY_AUDIO_SETTINGS" />',
  '<uses-permission android:name="android.permission.CAMERA" />',
  '<uses-feature android:name="android.hardware.microphone" android:required="false" />',
  '<uses-feature android:name="android.hardware.camera" android:required="false" />',
];
const missing = lines.filter((l) => !xml.includes(l.match(/android:name="([^"]+)"/)[1]));
if (missing.length) {
  if (!xml.includes("</manifest>")) throw new Error("Unexpected AndroidManifest.xml");
  xml = xml.replace("</manifest>", "    " + missing.join("\n    ") + "\n</manifest>");
  writeFileSync(path, xml);
}
console.log("Manifest ready:", missing.length, "entries added");
