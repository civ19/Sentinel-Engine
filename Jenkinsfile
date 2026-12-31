pipeline {
    agent none
    stages {
        stage('Firmware build') {
            agent { docker { image 'espressif/idf:v5.5.5' } }
            steps {
                dir('sentinel_firmware') {
                    sh '''
                        . /opt/esp/idf/export.sh
                        idf.py build
                    '''
                }
            }
        }
    }
}
