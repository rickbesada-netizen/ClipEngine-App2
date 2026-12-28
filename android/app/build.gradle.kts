plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

// -Pabi=x86_64 is only for the emulator test; phones get arm64-v8a.
val abi = (findProperty("abi") as String?) ?: "arm64-v8a"
val buildNumber = ((findProperty("buildNumber") as String?) ?: "1").toInt()

android {
    namespace = "au.clipengine.app"
    compileSdk = 36
    defaultConfig {
        applicationId = "au.clipengine.app"
        minSdk = 26
        targetSdk = 34
        versionCode = buildNumber
        versionName = "1.9.$buildNumber"
        ndk { abiFilters += abi }
    }
    signingConfigs {
        // A fixed key, so a new APK installs over the old one and keeps your clips. It is public (it's in this repository),
        // so only install Clip Engine APKs you got from your own builds.
        create("sideload") {
            storeFile = file("sideload.keystore")
            storePassword = "clipengine"
            keyAlias = "clipengine"
            keyPassword = "clipengine"
        }
    }
    buildTypes {
        getByName("debug") { signingConfig = signingConfigs.getByName("sideload") }
        getByName("release") {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("sideload")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    packaging {
        jniLibs {
            useLegacyPackaging = true          // the programs must exist as real files to be run
            keepDebugSymbols += "**/*.zip.so"  // really a zip of ffmpeg's libraries, not a library
        }
    }
    lint { checkReleaseBuilds = false }
}

chaquopy {
    defaultConfig {
        version = "3.13"
        pip {
            install("numpy")
            install("pillow")
            install("flask")
            install("yt-dlp")
            install("yt-dlp-ejs")
            install("requests")
            install("certifi")
            install("mutagen")
            install("websockets")
            install("gdown")
            install("openpyxl")
            install("pypdf")
            install("google-auth==2.40.3")     // the last line that needs no compiled crypto library
            install("google-auth-oauthlib==1.2.2")
            install("google-auth-httplib2==0.2.0")
            install("google-api-core==2.25.1")
            install("wheels/google_api_python_client-0-py3-none-any.whl")  // made by tools/slim_google.py
        }
    }
    sourceSets.getByName("main") { srcDir("../../app") }  // the same app the Windows version runs
}

dependencies {
    implementation(platform("org.jetbrains.kotlin:kotlin-bom:1.8.22"))  // one Kotlin version for all libraries
    implementation("androidx.core:core:1.13.1")
    implementation("com.google.mlkit:face-detection:16.1.7")
    implementation("com.google.mlkit:text-recognition:16.0.1")
    implementation("io.github.junkfood02.youtubedl-android:ffmpeg:0.18.+")
}
