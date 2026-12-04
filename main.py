"""KatsuDon Editor. Run from the repository root: python main.py"""
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    from ui.gui import main
    main()
