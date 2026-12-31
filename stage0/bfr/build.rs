use std::process::Command;

fn main() {
    println!("cargo:rerun-if-env-changed=BFR_PYTHON");
    println!("cargo:rerun-if-changed=word_patterns.py");
    for module in [
        "bfcore",
        "bytebf",
        "wordops",
        "runtimeops",
        "ref_s1",
        "s1_to_bf",
    ] {
        println!("cargo:rerun-if-changed=../../stage1/{module}.py");
    }
    let out = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap()).join("words.bin");
    let python = std::env::var_os("BFR_PYTHON")
        .unwrap_or_else(|| if cfg!(windows) { "python" } else { "python3" }.into());
    let generated = Command::new(python)
        .args(["-B", "word_patterns.py"])
        .arg(&out)
        .status();
    match generated {
        Ok(status) => assert!(status.success(), "word pattern generation failed"),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
            println!("cargo:warning=Python unavailable, --word will use the interpreter");
            std::fs::write(out, []).unwrap();
        }
        Err(err) => panic!("cannot generate word patterns: {err}"),
    }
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
