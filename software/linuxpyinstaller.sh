# Makes ../../HaasoscopePro_Linux/HaasoscopePro_Linux.zip. Run it from the software directory, with the packages of
# requirements.txt and PyInstaller installed for $PYTHON (default: ~/venv/bin/python3, see the README).
set -e
PYTHON="${PYTHON:-$HOME/venv/bin/python3}"

rm -rf build
rm -rf dist

"$PYTHON" -m PyInstaller HaasoscopeProQt.py
"$PYTHON" -m PyInstaller dummy_scope/dummy_server.py

rm -rf ../../HaasoscopePro_Linux
mkdir ../../HaasoscopePro_Linux

mkdir "../../HaasoscopePro_Linux/adc board firmware"
mkdir "../../HaasoscopePro_Linux/adc board firmware/output_files"
cp "../adc board firmware/output_files/coincidence_auto.rpd" "../../HaasoscopePro_Linux/adc board firmware/output_files/"
cp "../adc board firmware/output_files/coincidence_compressed_auto.rpd" "../../HaasoscopePro_Linux/adc board firmware/output_files/"
cp "../adc board firmware/blaster.rules" "../../HaasoscopePro_Linux/adc board firmware/"

mv dist/HaasoscopeProQt ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt
mv dist/dummy_server/dummy_server ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/

cp *.ui ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/
cp icon.png ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/
cp haasoscope.fir ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/
cp libftd2xx.so ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/
cp ft245.rules ../../HaasoscopePro_Linux/Linux_HaasoscopeProQt/

rm -rf build
rm -rf dist

# (from ../.., so that the paths in the zip start with HaasoscopePro_Linux/ rather than ../../)
(cd ../.. && zip -rq HaasoscopePro_Linux.zip HaasoscopePro_Linux)
mv ../../HaasoscopePro_Linux.zip ../../HaasoscopePro_Linux/
