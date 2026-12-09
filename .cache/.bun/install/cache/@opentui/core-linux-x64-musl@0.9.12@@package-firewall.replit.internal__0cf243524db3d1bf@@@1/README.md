## @opentui/core-linux-x64-musl

> Prebuilt linux-x64-musl binaries for `@opentui/core`.

`opentui.h` beside `libopentui.so` is the C ABI header that this library was built from (FNV-1a 64 `0x95c14bf82763459a`). A C host compiles against it and links the library in this directory. For the Rust crates in packages/rust, set `OPENTUI_LIB_DIR` to this directory and turn off their default `static` feature (`default-features = false`), since this package has no static library; their build fails when the header differs from the one their bindings were generated from. See [C](https://opentui.com/docs/native/c).