# Jarvis Android App (Capacitor)

## 1. Set Your Render URL
Open `www/index.html` and replace `<PASTE_YOUR_RENDER_URL_HERE>` on `API_BASE_URL` with your live Render URL (e.g. `https://jarvis-api.onrender.com`), or enter it once in the Server URL setting inside the Login modal.

## 2. Generate the Android Project & Build `app-debug.apk`
Prerequisites: **Node.js (18+)**, **JDK 17+**, and **Android Studio / Android SDK** (`ANDROID_HOME` configured).

```powershell
cd android-app
npm install
npx cap add android
npx cap sync android
cd android
.\gradlew.bat assembleDebug
```

The generated APK will be at:
`android-app/android/app/build/outputs/apk/debug/app-debug.apk`
