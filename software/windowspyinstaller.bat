rem Makes ..\..\HaasoscopePro_Windows\HaasoscopePro_Windows.zip. Run it from the software directory, with the packages
rem of requirements.txt and PyInstaller installed for %PYTHON% (default: python).
if not defined PYTHON set PYTHON=python

rmdir /s /q build
rmdir /s /q dist

%PYTHON% -m PyInstaller HaasoscopeProQt.py || exit /b 1
%PYTHON% -m PyInstaller dummy_scope\dummy_server.py || exit /b 1

rmdir /s /q ..\..\HaasoscopePro_Windows
mkdir ..\..\HaasoscopePro_Windows

mkdir "..\..\HaasoscopePro_Windows\adc board firmware"
mkdir "..\..\HaasoscopePro_Windows\adc board firmware\output_files"
copy "..\adc board firmware\output_files\coincidence_auto.rpd" "..\..\HaasoscopePro_Windows\adc board firmware\output_files\"
copy "..\adc board firmware\output_files\coincidence_compressed_auto.rpd" "..\..\HaasoscopePro_Windows\adc board firmware\output_files\"

move dist\HaasoscopeProQt ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt
move dist\dummy_server\dummy_server.exe ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt\

copy *.ui ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt\
copy icon.png ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt\
copy haasoscope.fir ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt\
copy ftdi_setup.exe ..\..\HaasoscopePro_Windows\Windows_HaasoscopeProQt\

rmdir /s /q build
rmdir /s /q  dist

powershell Compress-Archive -Path "..\..\HaasoscopePro_Windows" -DestinationPath "..\..\HaasoscopePro_Windows\HaasoscopePro_Windows.zip"
