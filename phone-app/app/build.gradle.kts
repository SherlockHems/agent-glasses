plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.agentglasses.phone"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.agentglasses.phone"
        minSdk = 31
        targetSdk = 35
        versionCode = 20
        versionName = "0.8.0"
        ndk { abiFilters += "arm64-v8a" }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    buildFeatures {
        buildConfig = true
    }

    // 和眼镜端共用的纯 Kotlin 协议代码（下行音频切块 / 拼块 / 编解码），单元测试也测它
    sourceSets["main"].java.srcDir("../../glass-app/proto/java")

    testOptions {
        unitTests.isReturnDefaultValues = true
        // OpusPackTest.exportForMacBench：-PopusExport=<目录> 时导出手机同款编码的包给 Mac 端转写实测
        unitTests.all { t -> t.systemProperty("glass.opus.export", (project.findProperty("opusExport") ?: "").toString()) }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    androidResources {
        // 眼镜 APK 本身已压缩，原样存放
        noCompress += "apk"
    }

    packaging {
        resources {
            excludes += setOf("/META-INF/{AL2.0,LGPL2.1}", "META-INF/*.kotlin_module")
        }
    }
}

// ---- 把眼镜端 APK 作为 assets/glassear.apk 打进手机 APK ----
// 按顺序找：-PglassApk=<路径> 指定的 → ../glass-app 编出的 debug APK → ../dist/GlassEar-<版本>.apk 里版本号最大的（按数字逐段比，0.3.10 > 0.3.9）。
// 运行时 GlassService.prepareGlassApk() 把它拷到 filesDir，给 CUSTOM_APP 的 glassesApkPath 用（手机 App 每次进程重启都会拷一次，
// 所以改了眼镜端要先重编 glass-app 再编这里，否则会把旧版装回眼镜）。
abstract class CopyGlassApk : DefaultTask() {
    @get:InputFile abstract val apk: RegularFileProperty
    @get:OutputDirectory abstract val outputDir: DirectoryProperty

    @TaskAction
    fun run() {
        val out = outputDir.get().asFile
        out.mkdirs()
        val src = apk.get().asFile
        src.copyTo(File(out, "glassear.apk"), overwrite = true)
        logger.lifecycle("glassear.apk <- ${src.path} (${src.length()} bytes)")
    }
}

fun latestGlassEarApk(dist: File): File? {
    val re = Regex("""GlassEar-(\d+(?:\.\d+)*)\.apk""")
    val cands = (dist.listFiles() ?: emptyArray()).mapNotNull { f ->
        re.matchEntire(f.name)?.let { m -> Pair(m.groupValues[1].split('.').map { it.toInt() }, f) }
    }
    val cmp = Comparator<List<Int>> { a, b ->
        for (i in 0 until maxOf(a.size, b.size)) {
            val d = (a.getOrElse(i) { 0 }).compareTo(b.getOrElse(i) { 0 })
            if (d != 0) return@Comparator d
        }
        0
    }
    return cands.maxWithOrNull { x, y -> cmp.compare(x.first, y.first) }?.second
}

val copyGlassApk = tasks.register<CopyGlassApk>("copyGlassApk") {
    // 放进 provider：真要打包时才找，没编过眼镜端也能同步工程、跑单元测试
    apk.set(layout.file(provider {
        val override = project.findProperty("glassApk")?.toString()
        val root = rootProject.projectDir
        if (!override.isNullOrBlank()) file(override)
        else File(root, "../glass-app/app/build/outputs/apk/debug/app-debug.apk").takeIf { it.isFile }
            ?: latestGlassEarApk(File(root, "../dist"))
            ?: throw GradleException("找不到眼镜端 APK。先编眼镜端：cd ../glass-app && ./gradlew assembleDebug，再回来编手机端；也可以用 -PglassApk=<APK 路径> 指定。")
    }))
}

androidComponents {
    onVariants { variant ->
        variant.sources.assets?.addGeneratedSourceDirectory(copyGlassApk, CopyGlassApk::outputDir)
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    // 手机端 SDK（CXR-L），只在 maven.rokid.com 上有；归 Rokid 所有，使用要遵守它的条款，不随本仓库发布
    implementation("com.rokid.cxr:client-l:1.1.2")
    // client-l 的 pom 把这两个标成 runtime；我们代码里要直接引用（StateFlow 出现在 CxrSession 签名里），显式加到编译期
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
    implementation("com.google.code.gson:gson:2.10.1")
    implementation("org.nanohttpd:nanohttpd:2.3.1")
    // 0.5.2 省流量：Opus 编码（libopus 的纯 Java 移植，Mac 端用 libopus 解；纯 Java 才能在电脑上跑单元测试对拍）
    implementation("io.github.jaredmdobson:concentus:1.0.2")
    testImplementation("junit:junit:4.13.2")
    // 0.5.3：单元测试要真的 org.json（android.jar 里的是空壳，isReturnDefaultValues 下 toString 全回 null），测 keepopen 序列化
    testImplementation("org.json:json:20240303")
}
