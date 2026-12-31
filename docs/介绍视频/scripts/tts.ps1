# Local TTS via Windows SAPI (text never leaves this machine).
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File tts.ps1 -Dir <workdir>
# Reads <workdir>\lines.json (UTF-8); writes tts\<id>.wav (16 kHz mono) and tts\<id>.wav.log (word timing).
# Keep this file pure ASCII: Windows PowerShell 5.1 reads scripts as GBK. Chinese text goes through JSON only.
param([string]$Dir)
$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies System.Speech -TypeDefinition @"
using System; using System.IO; using System.Globalization; using System.Speech.Synthesis; using System.Speech.AudioFormat;
public static class TTS {
  public static int Speak(string text, string voice, string wav, string log, int rate) {
    var ci = (CultureInfo)CultureInfo.InvariantCulture.Clone();
    int n = 0;
    using (var synth = new SpeechSynthesizer()) {
      synth.SelectVoice(voice);
      synth.Rate = rate;
      synth.SetOutputToWaveFile(wav, new SpeechAudioFormatInfo(16000, AudioBitsPerSample.Sixteen, AudioChannel.Mono));
      synth.SpeakProgress += (s, e) => {
        n++;
        File.AppendAllText(log, e.AudioPosition.TotalMilliseconds.ToString("F1", ci) + "\t" + e.CharacterPosition + "\t" + e.Text + "\n", new System.Text.UTF8Encoding(false));
      };
      synth.Speak(text);
    }
    return n;
  }
}
"@
if (-not (Test-Path (Join-Path $Dir 'tts'))) { New-Item -ItemType Directory -Path (Join-Path $Dir 'tts') | Out-Null }
$items = [System.IO.File]::ReadAllText((Join-Path $Dir 'lines.json'), [System.Text.Encoding]::UTF8) | ConvertFrom-Json
foreach ($it in $items) {
  $wav = Join-Path $Dir ('tts\' + $it.id + '.wav')
  $log = $wav + '.log'
  if (Test-Path $log) { Remove-Item $log }
  $n = [TTS]::Speak($it.text, $it.voice, $wav, $log, [int]$it.rate)
  Write-Output ($it.id + ' tokens=' + $n)
}
