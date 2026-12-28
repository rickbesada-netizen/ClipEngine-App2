#!/usr/bin/env bash
# Builds the two small programs the phone needs: whisper.cpp (transcription) and QuickJS (yt-dlp needs it for YouTube).
# Usage: build_native.sh <abi> <output jniLibs folder>
set -euo pipefail
ABI=$1; OUT=$2/$ABI; mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
NDK=${ANDROID_NDK_LATEST_HOME:-$ANDROID_NDK_ROOT}
WORK=$(mktemp -d); cd "$WORK"
git clone -q --depth 1 -b v1.9.6 https://github.com/ggml-org/whisper.cpp
git clone -q --depth 1 -b v0.19.0 https://github.com/quickjs-ng/quickjs
COMMON=(-DCMAKE_TOOLCHAIN_FILE="$NDK/build/cmake/android.toolchain.cmake" -DANDROID_ABI="$ABI" -DANDROID_PLATFORM=android-26
        -DANDROID_STL=c++_static -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF "-DCMAKE_EXE_LINKER_FLAGS=-Wl,-z,max-page-size=16384")
STRIP=$(ls "$NDK"/toolchains/llvm/prebuilt/*/bin/llvm-strip)

whisper() { # name, extra flags...
  local name=$1; shift
  cmake -S whisper.cpp -B "w-$name" "${COMMON[@]}" -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF "$@" >/dev/null
  cmake --build "w-$name" -j"$(nproc)" --target whisper-cli
  cp "w-$name/bin/whisper-cli" "$OUT/lib$name.so"; "$STRIP" "$OUT/lib$name.so"
}
if [ "$ABI" = arm64-v8a ]; then
  whisper whisper -DGGML_CPU_ARM_ARCH=armv8-a                    # any 64-bit phone
  whisper whisperfast -DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16 # phones from about 2018 on, several times faster
else
  whisper whisper -DGGML_AVX=OFF -DGGML_AVX2=OFF -DGGML_FMA=OFF -DGGML_F16C=OFF -DGGML_BMI2=OFF
fi
cmake -S quickjs -B qjs "${COMMON[@]}" >/dev/null
cmake --build qjs -j"$(nproc)" --target qjs_exe
cp "$(find qjs -maxdepth 2 -name qjs -type f)" "$OUT/libqjs.so"; "$STRIP" "$OUT/libqjs.so"
# ffmpeg's libraries expect the C++ runtime next to them
TRIPLE=$([ "$ABI" = arm64-v8a ] && echo aarch64-linux-android || echo x86_64-linux-android)
cp "$(ls "$NDK"/toolchains/llvm/prebuilt/*/sysroot/usr/lib/"$TRIPLE"/libc++_shared.so)" "$OUT/"
ls -la "$OUT"
