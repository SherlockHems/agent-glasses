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

// 眼镜端小程序 GlassEar（装进 Rokid 眼镜，系统是 YodaOS-Sprite）。
// 先在这里 ./gradlew assembleDebug，再去 ../phone-app 编手机端：它会把这里编出的 APK 打进手机 App 的 assets。
rootProject.name = "glass-app"
include(":app")
