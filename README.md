## Haasoscope Pro

An affordable 2 GHz 3.2 GS/s 12 bit open-source open-hardware expandable USB oscilloscope

<img src="software/GUI.png" width="700">

## Links

Available on [CrowdSupply](https://www.crowdsupply.com/andy-haas/haasoscope-pro) and [Mouser](https://www.mouser.com/c/?q=Haasoscope) and [eBay](https://www.ebay.com/sch/i.html?_nkw=Haasoscope+)

[Hackaday.io page](https://hackaday.io/project/200773-haasoscope-pro)

[Schematics PDF](adc%20board/haasoscope_pro_adc_fpga_board_schematics.pdf)

[Routing image](adc%20board/haasoscope_pro_adc_fpga_board_routing.png)

[Firmware overview](adc%20board%20firmware/schematic.pdf)

[Software overview](software/diagram.png)

## Video tutorials

See this [YouTube Playlist](https://www.youtube.com/playlist?list=PLB1iz3MRh5DiKQQmUUNoTf2oo_m5qS00k) !

## Software and firmware versions

- "main" branch currently has v33 firmware and software
- Software 33.x works with firmware 33 (the software's major version is the firmware version it works with, and comes with)
- "v32_test" branch: new development is happening here
- old: "v29" branch has v29 firmware and adds more software features
- old: "v27" branch has v27 firmware that shipped with the first round of units

To use a different branch, do <code>git pull && git checkout "branchname"</code>.
For v30+ you can [download a release](https://github.com/drandyhaas/HaasoscopePro/releases) zip file for your platform (Windows, Mac, Linux).
Then run the new software. At startup it offers to update boards that have older firmware than the one it works with (you can also do it any time with the "Update firmware" menu item); afterwards restart the software, and power cycle boards whose firmware was older than v29 (newer ones reload the firmware automatically). For a board with newer firmware, it offers to get the newer software, or to install its own firmware (a downgrade). Don't unplug or power off a board while its firmware is being written: if an update fails partway, the board keeps running its old firmware, so try the update again before powering it off (a board whose flash memory is only partly written can't start up, and then needs its firmware loaded over JTAG, with coincidence.jic).
The software also checks at startup whether a newer release is available, and offers to open its download page.

## Quick start for Windows / Mac (M1+) / Linux (Ubuntu)

1) [Download a release](https://github.com/drandyhaas/HaasoscopePro/releases) zip file for your OS
2) Install [FTDI D2xx driver](https://ftdichip.com/drivers/d2xx-drivers/) for your OS:
- for Windows: run the setup exe at <code>ftdi_setup.exe</code>
- for Mac: <code>sudo mkdir -p /usr/local/lib; sudo cp libftd2xx.dylib /usr/local/lib/</code> 
- for Linux: <code>sudo cp libftd2xx.so /usr/lib/</code>
3) Plug Haasoscope Pro into your computer via USB (5V 2A at least!)
4) Run **HaasoscopeProQt** in the <code>(OS)_HaasoscopeProQt</code> directory

## Fuller way of running

1) Install python3 and git for your operating system
2) Get code: <code>git clone https://github.com/drandyhaas/HaasoscopePro.git</code>
3) <code>cd HaasoscopePro/software</code>
4) Make a Python virtual environment for it (needed on recent Linux and macOS, where <code>pip install</code> otherwise fails with "externally-managed-environment"), and activate it:<br>
   <code>python3 -m venv ~/venv</code> and then <code>source ~/venv/bin/activate</code><br>
   on Windows: <code>python -m venv %USERPROFILE%\venv</code> and then <code>%USERPROFILE%\venv\Scripts\activate</code><br>
   (activate it again in each new terminal before running the software)
5) Install dependencies: <code>pip install -r requirements.txt</code>
6) Install FTDI driver (see Quick start above)
7) Plug Haasoscope Pro into your computer via USB (5V 2A at least!)
8) Run: <code>python HaasoscopeProQt.py</code>

## Tips

- If not enough power is being supplied, plug in via a [powered USB hub](https://a.co/d/hfAtVhl), a [USB PD hub with 15W reserved for ports](https://a.co/d/174I3v8), or use an external [5-24V 20W+ power adapter with 2.1mm plug](https://a.co/d/1EkzLRP)
- If you get security issues on Mac, do: <code>xattr -cr Mac_HaasoscopeProQt</code>
- If the board is not found on Linux, use this udev rule and then plug it in: <code>sudo cp ft245.rules /etc/udev/rules.d/</code>
- If you get an error like "qt.qpa.plugin: Could not load the Qt platform plugin "xcb" in "" even though it was found", try: <code>sudo apt install libxcb-xinerama0</code>

## Support

- Ask a question in the [discussions forum](https://github.com/drandyhaas/HaasoscopePro/discussions)
- Post bugs or requests in the [issues section](https://github.com/drandyhaas/HaasoscopePro/issues)

## Making a release

1) Set <code>softwareversion</code> in [software/scope_state.py](software/scope_state.py) to the new version, e.g. "33.1". If the firmware changed, it gets the next major version, and so does the software: set <code>version</code> in command_processor.v to e.g. 34 (<code>version_minor</code> stays 0), rebuild it, commit its <code>output_files</code> (the software installs <code>coincidence_auto.rpd</code>), and make the software version "34.0" ([a test](software/test/test_firmware_version.py) checks that they agree).
2) Merge it to main, then tag main with the version and push the tag: <code>git tag 33.1-beta && git push origin 33.1-beta</code> (the tag, without its "-beta" ending, must be the software version).
3) The [Build workflow](.github/workflows/build.yml) then builds and tests the Windows, Mac and Linux zips and makes a draft release with them. Try them, edit the release notes, and publish it: from then on, the software offers the update to everyone when they start it, and the new software offers its firmware to their boards.

## Repository structure

- [adc board](adc%20board/): Design files and documentation for the main board, based on Eagle 9.6.2
- [adc board firmware](adc%20board%20firmware/): Quartus lite project and documentation for the Altera Cyclone IV FPGA firmware
- [case](case/): Front and back PCB panels for the aluminum case
- [other](other/): Other files like safety docs, jlc files, and ftdi template
- [software](software/): Python files and documentation for the oscilloscope program
- [sub boards](sub%20boards/): Eagle design files and documentation for smaller test boards that were used during development

## 2 GHz Active Probe

All designs for the accompanying Haasoscope Pro-be active probe are in a [separate repository](https://github.com/drandyhaas/oshw-active-probe)

## Other GUIs

 - [ngscopeclient](https://www.ngscopeclient.org/) is a very powerful multi-instrument analysis suite. HaasoscopeProQt must be running, which then automatically opens the LAN port and accepts connections from ngscopeclient. See the ngscopeclient user manual for details.
