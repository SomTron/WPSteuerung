from abc import ABC, abstractmethod


class HardwareInterface(ABC):
    """Abstract base class defining the hardware interface contract."""
    
    @abstractmethod
    def init_gpio(self) -> None:
        """Initialize GPIO pins."""
        pass
    
    @abstractmethod
    async def init_lcd(self) -> None:
        """Initialize LCD display."""
        pass
    
    @abstractmethod
    def set_compressor_state(self, state: bool) -> bool:
        """Setzt den Kompressor und liefert True nur bei erfolgreicher Schaltung."""
        pass
    
    @abstractmethod
    def read_pressure_sensor(self) -> bool:
        """
        Read pressure sensor state.
        
        Returns:
            True if pressure OK, False if error
        """
        pass
    
    @abstractmethod
    def write_lcd(self, line1: str = "", line2: str = "", line3: str = "", line4: str = "") -> bool:
        """
        Write text to LCD display. True = geschrieben (oder bewusst
        uebersprungen, z. B. Mock ohne Anzeige), False = Schreibfehler.
        
        Args:
            line1-4: Text for each line (max 20 chars)
        """
        pass
    
    @abstractmethod
    def cleanup(self) -> None:
        """Clean up hardware resources."""
        pass
