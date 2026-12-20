pluginManagement {
    repositories {
        google()
        mavenCentral()
        gradlePluginPortal()
    }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {
        google()
        mavenCentral()
        maven { url = uri("https://maven.rokid.com/repository/maven-public/") }
    }
}
// 眼镜 / 手机 SDK（com.rokid.cxr:*）归 Rokid 所有，编译时从 maven.rokid.com 下载，不随本仓库发布；使用它要遵守 Rokid 的 SDK 条款。
rootProject.name = "GlassPhone"
include(":app")
// 手机 APK 里内置的 assets/glassear.apk 来自 ../glass-app 的编译产物，先编眼镜端（查找顺序见 app/build.gradle.kts 的 copyGlassApk）。
