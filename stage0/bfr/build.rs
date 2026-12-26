fn main() {
    println!("cargo:rerun-if-changed=src/lzma_decode.c");
    println!("cargo:rerun-if-changed=../lzma/LzmaDec.c");
    println!("cargo:rerun-if-changed=../lzma/LzmaDec.h");
    cc::Build::new()
        .file("../lzma/LzmaDec.c")
        .file("src/lzma_decode.c")
        .include("../lzma")
        .opt_level(3)
        .compile("bfr_lzma");
}
