use std::{env, path::PathBuf, process::Command};

fn main() {
    let manifest_dir = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").unwrap());
    let vendor = manifest_dir.join("vendor");
    let out_dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    for f in ["lz4.h", "lz4.c", "zstd.h", "zstddeclib.c", "kfast_decode.c"] {
        println!("cargo:rerun-if-changed={}", vendor.join(f).display());
    }

    let is_vita = env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("vita");
    let (cc, ar): (String, String) = if is_vita {
        let sdk = env::var("VITASDK").unwrap_or_else(|_| "/opt/vitasdk".into());
        (
            format!("{sdk}/bin/arm-vita-eabi-gcc"),
            format!("{sdk}/bin/arm-vita-eabi-ar"),
        )
    } else {
        (
            env::var("CC").unwrap_or_else(|_| "cc".into()),
            env::var("AR").unwrap_or_else(|_| "ar".into()),
        )
    };

    let mut objs = Vec::new();
    for src in ["lz4.c", "zstddeclib.c", "kfast_decode.c"] {
        let obj = out_dir.join(src.replace(".c", ".o"));
        let mut cmd = Command::new(&cc);
        cmd.arg("-O3")
            .arg("-DZSTD_DISABLE_ASM=1")
            .arg("-I")
            .arg(&vendor);
        if is_vita {
            cmd.args([
                "-mcpu=cortex-a9",
                "-mfpu=neon",
                "-mfloat-abi=hard",
                "-ffunction-sections",
                "-fdata-sections",
                "-fno-common",
            ]);
        }
        cmd.arg("-c").arg(vendor.join(src)).arg("-o").arg(&obj);
        let status = cmd.status().unwrap_or_else(|e| panic!("failed to run {cc}: {e}"));
        assert!(status.success(), "C compilation failed for {src}");
        objs.push(obj);
    }

    let lib = out_dir.join("libkfast_core.a");
    let mut ar_cmd = Command::new(&ar);
    ar_cmd.arg("rcs").arg(&lib);
    for o in &objs {
        ar_cmd.arg(o);
    }
    let status = ar_cmd.status().unwrap_or_else(|e| panic!("failed to run {ar}: {e}"));
    assert!(status.success(), "ar failed for libkfast_core.a");

    println!("cargo:rustc-link-search=native={}", out_dir.display());
    println!("cargo:rustc-link-lib=static=kfast_core");
}
