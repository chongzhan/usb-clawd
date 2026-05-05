// USB-Clawd firmware for Arduino Nano.
// Listens on serial @ 9600 baud. Commands:
//   '1' / 't' — single pulse (Stop hook: Claude finished a turn).
//   '3'       — triple pulse (Notification hook: Claude needs your attention).

const int SOLENOID_PIN = 9;
const int LED_PIN      = LED_BUILTIN;
const unsigned long PULSE_MS = 200;   // pulse width
const unsigned long GAP_MS   = 100;   // gap between triple pulses

void pulse() {
  digitalWrite(SOLENOID_PIN, HIGH);
  digitalWrite(LED_PIN, HIGH);
  delay(PULSE_MS);
  digitalWrite(SOLENOID_PIN, LOW);
  digitalWrite(LED_PIN, LOW);
}

void triplePulse() {
  for (int i = 0; i < 3; i++) {
    pulse();
    if (i < 2) delay(GAP_MS);
  }
}

void setup() {
  pinMode(SOLENOID_PIN, OUTPUT);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(SOLENOID_PIN, LOW);
  digitalWrite(LED_PIN, LOW);

  Serial.begin(9600);

  // Boot blink — proves firmware is alive without firing the solenoid.
  for (int i = 0; i < 3; i++) {
    digitalWrite(LED_PIN, HIGH); delay(80);
    digitalWrite(LED_PIN, LOW);  delay(80);
  }
  Serial.println("clawd-ready");
}

void loop() {
  if (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '1' || c == 't') {
      pulse();
      Serial.println("pulse");
    } else if (c == '3') {
      triplePulse();
      Serial.println("pulse3");
    }
  }
}
