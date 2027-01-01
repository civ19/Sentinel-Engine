pipeline {
    agent none

    triggers {
        pollSCM('H/15 * * * *')
    }

    options {
        timeout(time: 20, unit: 'MINUTES')
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '25'))
    }

    stages {
        stage('Firmware build') {
            when { 
                beforeAgent true
                anyOf {
                    changeset "sentinel_firmware/**"
                    expression { currentBuild.changeSets.isEmpty() }
                }
             }
            agent { docker { image 'espressif/idf:v5.5.5' } }
            steps {
                dir('sentinel_firmware') {
                    sh '''
                        . /opt/esp/idf/export.sh

                        # set-target is fullclean + sdkconfig regen, so only pay for it
                        # when the workspace is missing or was configured for the wrong chip
                        if ! grep -q '^CONFIG_IDF_TARGET="esp32s3"' sdkconfig 2>/dev/null; then
                            idf.py set-target esp32s3
                        fi

                        idf.py build
                    '''
                }
            }
        }

        stage('Firmware tests build') {
            when {
                beforeAgent true
                anyOf {
                    changeset "sentinel_firmware/**"
                    expression { currentBuild.changeSets.isEmpty() }
                }
            }
            agent { docker { image 'espressif/idf:v5.5.5' } }
            steps {
                dir('sentinel_firmware/test_app') {
                    sh '''
                        . /opt/esp/idf/export.sh

                        # set-target is fullclean + sdkconfig regen, so only pay for it
                        # when the workspace is missing or was configured for the wrong chip
                        if ! grep -q '^CONFIG_IDF_TARGET="esp32s3"' sdkconfig 2>/dev/null; then
                            idf.py set-target esp32s3
                        fi

                        idf.py build
                    '''
                }
            }
        }

        stage('Backend build & test') {
            agent { docker { image 'eclipse-temurin:21-jdk' } }
            when { anyOf { changeset "sentinel_server/**"; expression { currentBuild.changeSets.isEmpty() } } }
            steps {
                dir('sentinel_server/sentinel-api') {
                    withCredentials([
                        string(credentialsId: 'server-pass',       variable: 'SERVER_PASS'),
                        file(credentialsId:   'sentinel-keystore', variable: 'KEYSTORE')
                    ]) {
                        sh '''
                            cp "$KEYSTORE" src/main/resources/keystore.p12
                            sh ./mvnw -B package

                            # assert the credential really landed in the artifact -- a jar without the
                            # keystore starts fine and then dies at SSL init
                            jar tf target/sentinel-api-0.0.1-SNAPSHOT.jar | grep -q 'BOOT-INF/classes/keystore.p12' \
                            || { echo "keystore.p12 missing from the jar -- is sentinel-keystore bound?"; exit 1; }
                        '''
                    }
                }
            }
            post {
                always {
                    junit allowEmptyResults: true,
                          testResults: 'sentinel_server/sentinel-api/target/surefire-reports/*.xml'
                }
            }
        }

        stage('Verify & package firmware') {
            when {
                beforeAgent true
                anyOf {
                    changeset "sentinel_firmware/**"
                    expression { currentBuild.changeSets.isEmpty() }
                }
            }
            agent { docker { image 'python:3.12-slim' } }
            steps {
                sh '''
                    python3 tools/sentinel.py verify \
                        --bin sentinel_firmware/build/Sentinel-Engine.bin
                    python3 tools/sentinel.py publish \
                        --bin sentinel_firmware/build/Sentinel-Engine.bin \
                        --dry-run --out dist
                    cat dist/manifest.json
                '''
                archiveArtifacts artifacts: 'dist/*', fingerprint: true
            }
        }
    }
}