import java.io.File

plugins {
    alias(libs.plugins.android.library)
    id("com.chaquo.python")
}

chaquopy {
    defaultConfig {
        version = "3.11"
        pip {
            install("openai")
            install("httpx<0.28")
            install("pandas")
            install("numpy")
            install("requests")
            install("python-frontmatter")
            install("portalocker")
            install("pyyaml")
            install("tzdata")
        }
    }
}

android {
    namespace = "com.f1993yan.openInvest.core"
    compileSdk = 36

    defaultConfig {
        minSdk = 36

        ndk {
            abiFilters.addAll(setOf("arm64-v8a", "x86_64"))
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_11
        targetCompatibility = JavaVersion.VERSION_11
    }
}

val projectRootDir = project.rootDir
val appProjectDir = projectDir

tasks.register("copyPythonSources") {
    val srcDir = projectRootDir.parentFile
    val destDir = File(appProjectDir, "src/main/python")
    val androidPythonDir = File(appProjectDir, "src/main/python_android")
    val packageDirs = listOf("core", "utils", "agents", "db", "jobs", "services")

    inputs.files(packageDirs.map { File(srcDir, it) } + listOf(androidPythonDir))
    outputs.dir(destDir)

    doLast {
        destDir.deleteRecursively()
        destDir.mkdirs()

        val excludedDirs = setOf("__pycache__", ".pytest_cache", "cache_data")
        val excludedExts = setOf("pyc", "pyo", "db", "db-wal", "db-shm", "sqlite", "log", "lock")

        packageDirs.forEach { dirName ->
            val fromDir = File(srcDir, dirName)
            if (fromDir.exists()) {
                val targetDir = File(destDir, dirName)
                fromDir.walkTopDown()
                    .onEnter { dir -> dir.name !in excludedDirs }
                    .forEach { file ->
                        val rel = file.relativeTo(fromDir)
                        val relPath = rel.path.replace('\\', '/')
                        val ext = file.extension.lowercase()
                        if (relPath == "market_monitor_config.json" ||
                            relPath == "crawler_settings.json" ||
                            relPath == "ashare_allocation_state.json" ||
                            (ext in setOf("json", "md") && (relPath.startsWith("shadow_p7_") || relPath.startsWith("route_b_vs_p7_"))) ||
                            ext in excludedExts
                        ) {
                            return@forEach
                        }
                        val outFile = File(targetDir, rel.path)
                        if (file.isDirectory) {
                            outFile.mkdirs()
                        } else {
                            outFile.parentFile?.mkdirs()
                            file.copyTo(outFile, overwrite = true)
                        }
                    }
            }
        }

        if (androidPythonDir.exists()) {
            androidPythonDir.copyRecursively(destDir, overwrite = true)
        }
    }
}

tasks.named("preBuild") {
    dependsOn("copyPythonSources")
}

tasks.configureEach {
    if (name.startsWith("merge") && name.endsWith("PythonSources")) {
        dependsOn("copyPythonSources")
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.okhttp)
    implementation(libs.gson)
}
