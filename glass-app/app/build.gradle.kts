plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "dev.agentglasses.ear"
    compileSdk = 35

    defaultConfig {
        applicationId = "dev.agentglasses.ear"
        minSdk = 28
        // targetSdk 先用 28（YodaOS-Sprite 上社区实测能跑的第三方眼镜 APK 都是 minSdk/targetSdk 28；
        // 眼镜系统版本未知，target 高于系统 API 时行为不可预期）。
        // 风险：RECORD_AUDIO 是运行时权限，target 28 也必须运行时授予；眼镜上若弹不出 / 点不了授权框，
        // 录音会全部失败（App 会把 checkSelfPermission 和 requestPermissions 结果回报手机，/ear/status 里看 perm_record）。
        // target < 23 虽能安装即授权，但安卓 10+ 会先弹「权限审核」整页（眼镜上更难点），安卓 14 直接拒装，所以不用。
        targetSdk = 28
        versionCode = 20
        versionName = "0.6.0"
        // 眼镜是骁龙 AR1（64 位），但不确定用户态是否 32 位，两种 ABI 都带（cxr-service-bridge 两种 .so 都有）
        ndk { abiFilters += listOf("arm64-v8a", "armeabi-v7a") }
    }

    buildTypes {
        // debug 也开 R8 只做裁剪（-dontobfuscate 不改名）：Kotlin 标准库占 2.4MB，裁掉后 APK 从 5MB 降到约 1.5MB，
        // 经手机→蓝牙装进眼镜快很多。CXR-S 的 JNI 回调靠类名/方法名，proguard-rules.pro 里整包 keep。
        debug {
            // 0.3.0：眼镜上不用调试器；debuggable=true 时 ART 不做完整优化，转头检测每帧要 ~1ms CPU（实测 4%）
            isDebuggable = false
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android.txt"), "proguard-rules.pro")
        }
        release {
            isMinifyEnabled = true
            proguardFiles(getDefaultProguardFile("proguard-android.txt"), "proguard-rules.pro")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    // 和手机端共用的纯 Kotlin 协议代码（下行音频切块 / 拼块 / 编解码），手机工程也引用同一目录并做单元测试
    sourceSets["main"].java.srcDir("../proto/java")
    // nova 皮肤的字体（连同 OFL 授权书）和镜像页共用一份
    sourceSets["main"].assets.srcDir("../../hud_mirror/static/skins/nova/fonts")

    testOptions {
        unitTests.isIncludeAndroidResources = true
        unitTests.all { t ->
            // NovaShotTest：-PnovaCases=<取帧清单.json> -PnovaOut=<目录> 时按清单出图（tools/nova_shot.py 会带上）
            for (k in listOf("novaCases", "novaOut")) t.systemProperty(k, (project.findProperty(k) ?: "").toString())
            // Robolectric 第一次跑要下载安卓框架，走 gradle 同一个代理
            for (k in listOf("http.proxyHost", "http.proxyPort", "https.proxyHost", "https.proxyPort")) System.getProperty(k)?.let { t.systemProperty(k, it) }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    lint {
        // targetSdk 28 会触发 ExpiredTargetSdkVersion（只影响上架，不影响侧载）
        disable += "ExpiredTargetSdkVersion"
        abortOnError = false
        checkReleaseBuilds = false
    }

    packaging {
        // .so 和 dex 压缩存放（minSdk 28 默认不压缩），APK 更小
        jniLibs { useLegacyPackaging = true }
        dex { useLegacyPackaging = true }
        resources {
            excludes += setOf("/META-INF/{AL2.0,LGPL2.1}", "META-INF/*.kotlin_module")
        }
    }
}

kotlin {
    compilerOptions {
        jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)
    }
}

dependencies {
    // 眼镜端 SDK（CXR-S）的快照版，只在 maven.rokid.com 上有；归 Rokid 所有，使用要遵守它的条款，不随本仓库发布。
    // 版本取手机端 client-l 1.1.2 自己依赖的那个快照（比文档里的 20250519 新）
    implementation("com.rokid.cxr:cxr-service-bridge:1.0-20260715.121510-107")
    // 只有跑单元测试才下载：Robolectric 用真的 Skia 在电脑上画，不用模拟器
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    testImplementation("org.robolectric:robolectric:4.16")
}
